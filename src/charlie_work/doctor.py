from __future__ import annotations

import datetime
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import ApiWorkerConfig, OrchestratorConfig
from .doctor_allocation import _check_runner_allocation
from .doctor_cloud import CLOUD_HARNESS, _probe_cloud
from .doctor_config_drift import _check_aviator_required_checks, _check_triage_label_map
from .doctor_cross_repo import _check_cross_repo_escalations
from .doctor_external_checks import scan_dynamic_check_sources
from .doctor_local_backend import _check_local_issue_backend
from .doctor_worker_permissions import _check_claude_worker_permissions
from .doctor_sync_starvation import _check_sync_starvation
from .fleet_paths import fleet_dir, fleet_dir_virtualization
from .fleet_registry import read_fleet_registry
from . import layout
from .instrumentation import _db_path, query_events
from .github import (
    GitHubError,
    GitHubLike,
    ISSUE_LIST_FIELDS,
    ISSUE_VIEW_FIELDS,
    LABEL_LIST_FIELDS,
    PR_CHECKS_FIELDS,
    PR_LIST_FIELDS,
    PR_VIEW_FIELDS,
    PROBE_NUMBER_FIELDS,
    RECONCILE_ISSUE_FIELDS,
    RECONCILE_PR_FIELDS,
)
from .local_work_park import publishes_pull_requests
from .paths import RuntimePaths, prompt_override_dirs, resolved_layout
from .prompts import resolve_template
from ci_fleet.provenance import REFUSAL_STATE_FILENAME, load_refusal_streak
from .supervise import _self_deploy_state_path, orchestrator_root, try_acquire_supervisor_lock


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    ok: bool
    detail: str
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "severity": self.severity}


def workflow_job_names(repo_root: Path) -> set[str]:
    names: set[str] = set()
    workflows_dir = repo_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return names
    for candidate in sorted(workflows_dir.glob("*.y*ml")):
        try:
            raw = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if isinstance(job, dict) and job.get("name"):
                names.add(str(job["name"]))
            else:
                names.add(str(job_id))
    return names


def workflow_job_matrix_flags(repo_root: Path) -> dict[str, bool]:
    flags: dict[str, bool] = {}
    workflows_dir = repo_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return flags
    for candidate in sorted(workflows_dir.glob("*.y*ml")):
        try:
            raw = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            name = str(job["name"]) if job.get("name") else str(job_id)
            strategy = job.get("strategy")
            has_matrix = isinstance(strategy, dict) and isinstance(strategy.get("matrix"), dict)
            flags[name] = flags.get(name, False) or has_matrix
    return flags


def _tolerance_match_base_names(required: str, job_names: set[str]) -> list[str]:
    bases: list[str] = []
    for name in job_names:
        if not name:
            continue
        if required.startswith(f"{name} (") or required.startswith(f"{name} / "):
            bases.append(name)
        elif name.startswith(f"{required} (") or name.startswith(f"{required} / "):
            bases.append(name)
    return bases


def _check_name_match_kind(required: str, job_names: set[str]) -> str | None:
    if required in job_names:
        return "exact"
    if _tolerance_match_base_names(required, job_names):
        return "tolerance"
    return None


def _probe_worker_harness(
    add: Any, repo_root: Path, config: OrchestratorConfig, harness: str
) -> None:
    if harness == "devin-shell":
        from .devin_shell import DEFAULT_COMMAND_TEMPLATE, probe_devin

        effective_template = config.devin.shell_command or DEFAULT_COMMAND_TEMPLATE
        binary = effective_template[0]
        probe = probe_devin(repo_root, command=(binary, "--version"))
        add(
            "devin CLI probe",
            probe.ok,
            (probe.stdout.strip() or "ok") if probe.ok else (probe.error or probe.stderr.strip()),
        )
    elif harness == "opencode":
        _probe_opencode(add, repo_root, config)
    elif harness == CLOUD_HARNESS:
        _probe_cloud(add, repo_root, config)
    elif harness == "claude-code":
        from .claude_code import probe_claude

        _default_claude_binary = "claude"
        effective_command = config.claude_code.command
        binary = effective_command[0] if effective_command else _default_claude_binary
        probe = probe_claude(repo_root, command=(binary, "--version"))
        add(
            "claude CLI probe",
            probe.ok,
            (probe.stdout.strip() or "ok") if probe.ok else (probe.error or probe.stderr.strip()),
        )
    else:
        add(
            "adapter probe",
            True,
            f"adapter `{harness}` launches nothing itself — no CLI probe applies",
            severity="warning",
        )


def _probe_adapter(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    probed: set[str] = set()
    for entry in config.worker.chain:
        if entry.harness in probed:
            continue
        probed.add(entry.harness)
        _probe_worker_harness(add, repo_root, config, entry.harness)
    if "opencode" not in probed and any(e.harness == "opencode" for e in config.reviewer.chain):
        _probe_opencode(add, repo_root, config)


def _probe_opencode(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    from .claude_code import probe_claude
    from .opencode_worker import DEFAULT_COMMAND_TEMPLATE

    binary = (config.opencode.command or DEFAULT_COMMAND_TEMPLATE)[0]
    probe = probe_claude(repo_root, command=(binary, "--version"))
    add(
        "opencode CLI probe",
        probe.ok,
        (probe.stdout.strip() or "ok") if probe.ok else (probe.error or probe.stderr.strip()),
    )
    _probe_opencode_argv(add, repo_root, config, binary)
    _probe_review_config_visibility(add, config)


def _probe_review_config_visibility(add: Any, config: OrchestratorConfig) -> None:
    reviewers = [e for e in config.reviewer.chain if e.harness == "opencode"]
    if not reviewers:
        return
    declared, source = _host_opencode_providers()
    if not declared:
        return
    provider_of = {
        _review_model_provider(entry.model, config.opencode.provider) for entry in reviewers
    }
    used = sorted(provider_of & declared)
    if used:
        add(
            "opencode review provider visibility",
            True,
            f"review launches pin an empty OPENCODE_CONFIG_DIR, so {source}'s "
            f"definition(s) for {', '.join(used)} do NOT apply to reviewers. A reviewer "
            "still routes when that provider is built into the binary; a provider "
            "declared only here fails at launch with provider.no-route",
            severity="warning",
        )
        return
    add(
        "opencode review provider visibility",
        True,
        f"{source} declares provider(s) {', '.join(sorted(declared))}; review launches "
        "pin an empty config dir and will not load them (reviewer chain does not use them)",
        severity="warning",
    )


def _review_model_provider(model: str, default_provider: str) -> str:
    model = (model or "").strip()
    if not model:
        return default_provider
    return model.split("/", 1)[0] if "/" in model else default_provider


def _host_opencode_providers() -> tuple[frozenset[str], str]:
    import os

    candidates: list[Path] = []

    def add_config(root: Path) -> None:
        candidate = root / "opencode" / "opencode.json"
        if candidate not in candidates:
            candidates.append(candidate)

    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        add_config(Path(xdg))
    try:
        add_config(Path.home() / ".config")
    except (RuntimeError, OSError):
        pass
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        providers = payload.get("provider") if isinstance(payload, dict) else None
        if isinstance(providers, dict) and providers:
            return frozenset(str(name) for name in providers), str(path)
    return frozenset(), ""


def _probe_opencode_argv(
    add: Any,
    repo_root: Path,
    config: OrchestratorConfig,
    binary: str,
) -> None:
    from .claude_code import probe_claude
    from .opencode_worker import DEFAULT_COMMAND_TEMPLATE, sanitize_review_command_template

    template = tuple(config.opencode.command or DEFAULT_COMMAND_TEMPLATE)
    review_template = sanitize_review_command_template(template)
    posture_problems = []
    if "--standalone" not in review_template:
        posture_problems.append("missing the --standalone pin (the env posture would not apply)")
    if "--server" in review_template:
        posture_problems.append("still names --server (the review must own its private server)")
    add(
        "opencode review argv posture",
        not posture_problems,
        "; ".join(posture_problems) or "--standalone pinned and no --server",
    )
    if "--server" in template:
        add(
            "opencode review --server override",
            True,
            "opencode.command names --server; it is stripped from review launches "
            "(a review must run on its own private server)",
            severity="warning",
        )
    flags = [token for token in template[1:] if token.startswith("-")]
    if not flags:
        return
    probe = probe_claude(repo_root, command=(binary, "run", "--help"))
    if not probe.ok:
        add(
            "opencode run argv probe",
            False,
            probe.error or probe.stderr.strip() or "opencode run --help failed",
        )
        return
    help_text = probe.stdout
    level_choices = _opencode_log_level_choices(help_text)
    unknown: list[str] = []
    bad_values: list[str] = []
    for index, token in enumerate(template[1:], start=1):
        if not token.startswith("-"):
            continue
        name, sep, attached = token.partition("=")
        if name not in help_text:
            unknown.append(token)
            continue
        if name != "--log-level":
            continue
        value = attached if sep else (template[index + 1] if index + 1 < len(template) else "")
        if not value:
            bad_values.append("--log-level (no value)")
        elif level_choices and value not in level_choices:
            bad_values.append(f"--log-level {value} (choices: {'|'.join(sorted(level_choices))})")
        elif not level_choices:
            add(
                "opencode --log-level value",
                True,
                f"could not parse the choices from `run --help`; value {value!r} unverified",
                severity="warning",
            )
    if unknown or bad_values:
        add(
            "opencode run argv probe",
            False,
            "installed binary rejects launch flags: " + ", ".join(unknown + bad_values),
        )
        return
    add(
        "opencode run argv probe",
        True,
        f"all {len(flags)} template flag(s) accepted by `opencode run --help`",
    )


def _opencode_log_level_choices(help_text: str) -> set[str]:
    lines = help_text.splitlines()
    for index, line in enumerate(lines):
        if "--log-level" not in line:
            continue
        segment = line.split("--log-level", 1)[1]
        start = segment.find("<")
        if start >= 0 and ">" not in segment[start:] and index + 1 < len(lines):
            segment += " " + lines[index + 1]
        inner = (
            segment[segment.find("<") + 1 : segment.find(">")]
            if "<" in segment and ">" in segment
            else segment
        )
        return {
            choice.strip().strip("<>").lower()
            for choice in inner.split("|")
            if choice.strip().strip("<>").isalpha()
        }
    return set()


def _probe_api_worker(
    add: Any,
    paths: RuntimePaths,
    config: OrchestratorConfig,
    *,
    now: datetime.datetime | None = None,
) -> None:
    if config.api_worker == ApiWorkerConfig():
        return

    if not config.api_worker.enabled:
        add(
            "api_worker configured but disabled",
            True,
            "api_worker section is configured but disabled (enabled is false) — "
            "flip enabled to true to activate the paid api worker tier",
            severity="warning",
        )
        return

    import os
    from datetime import UTC, datetime

    from .api_budget import budget_status, ledger_path, load_ledger

    provider_name = config.api_worker.provider
    provider = config.api_worker.providers.get(provider_name)
    if provider is None:
        add(
            "api_worker provider",
            False,
            f"active provider {provider_name!r} is not in api_worker.providers",
        )
        return

    key_present = bool(os.environ.get(provider.api_key_env))
    add(
        "api_worker api key",
        key_present,
        f"env var {provider.api_key_env!r} is set"
        if key_present
        else f"env var {provider.api_key_env!r} is NOT set — api worker cannot launch",
    )

    from urllib.parse import urlparse

    parsed = urlparse(provider.base_url)
    url_ok = parsed.scheme == "https" and bool(parsed.netloc)
    add(
        "api_worker base url",
        url_ok,
        f"{provider.base_url} (https)"
        if url_ok
        else f"base_url {provider.base_url!r} is not a valid https URL",
    )

    ledger_file = ledger_path(paths.root)
    corrupt_before = (
        set(ledger_file.parent.glob(f"{ledger_file.name}.corrupt-*"))
        if ledger_file.parent.exists()
        else set()
    )
    ledger = load_ledger(ledger_file)
    corrupt_after = (
        set(ledger_file.parent.glob(f"{ledger_file.name}.corrupt-*"))
        if ledger_file.parent.exists()
        else set()
    )
    newly_quarantined = corrupt_after - corrupt_before
    if newly_quarantined:
        names = ", ".join(p.name for p in sorted(newly_quarantined))
        add(
            "api_worker budget ledger",
            False,
            f"ledger {ledger_file} was corrupt and quarantined: {names}",
        )
    else:
        add(
            "api_worker budget ledger",
            True,
            f"{ledger_file} ({'present, parsable' if ledger_file.exists() else 'not yet created'})",
        )

    resolved_now = now if now is not None else datetime.now(UTC)
    today = resolved_now.strftime("%Y-%m-%d")
    status = budget_status(ledger, config.api_worker.budget, today)
    daily_remaining = max(0.0, config.api_worker.budget.max_usd_per_day - status.spent_today_usd)
    lifetime_remaining = max(
        0.0, config.api_worker.budget.lifetime_usd - status.lifetime_spent_usd
    )
    add(
        "api_worker budget headroom",
        status.daily_headroom and status.lifetime_headroom,
        f"${status.spent_today_usd:.2f} spent today / ${config.api_worker.budget.max_usd_per_day:.2f} cap "
        f"(${daily_remaining:.2f} remaining, {'ok' if status.daily_headroom else 'exhausted'}); "
        f"${status.lifetime_spent_usd:.2f} spent lifetime / ${config.api_worker.budget.lifetime_usd:.2f} cap "
        f"(${lifetime_remaining:.2f} remaining, {'ok' if status.lifetime_headroom else 'exhausted'})",
        severity="warning",
    )


def _surface_sessions(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    from .claude_code import read_worker_records
    from . import worker_fate
    from .devin_shell import read_session_records

    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    if not sessions_dir.is_dir():
        add("launched sessions", True, "no sessions directory yet", severity="warning")
        return
    records = [*read_session_records(sessions_dir), *read_worker_records(sessions_dir)]
    failed = [record for record in records if record.error is not None]
    exited = [
        record
        for record in records
        if record.error is None and not worker_fate.is_alive(record.pid, record.process_start_time)
    ]
    detail = f"{len(records)} sidecar record(s): {len(failed)} failed, {len(exited)} exited"
    if failed or exited:
        issues = sorted({record.issue_number for record in [*failed, *exited]})
        detail += f" (issues: {issues}) — check per-session logs in {sessions_dir}"

        rate_limited = [r for r in records if getattr(r, "failure_kind", None) == "rate_limited"]
        quota_exhausted = [
            r for r in records if getattr(r, "failure_kind", None) == "quota_exhausted"
        ]
        provider_auth = [r for r in records if getattr(r, "failure_kind", None) == "provider_auth"]
        budget_exceeded = [
            r for r in records if getattr(r, "failure_kind", None) == "budget_exceeded"
        ]
        if rate_limited:
            rl_issues = sorted({r.issue_number for r in rate_limited})
            detail += f" | rate-limited: {rl_issues}"
        if quota_exhausted:
            qe_issues = sorted({r.issue_number for r in quota_exhausted})
            detail += f" | quota-exhausted: {qe_issues}"
        if provider_auth:
            pa_issues = sorted({r.issue_number for r in provider_auth})
            detail += f" | provider-auth: {pa_issues}"
        if budget_exceeded:
            be_issues = sorted({r.issue_number for r in budget_exceeded})
            detail += f" | budget-exceeded: {be_issues}"

    add("launched sessions", not failed, detail, severity="warning")

    if failed or exited:
        _surface_post_mortems(add, repo_root, sessions_dir, [*failed, *exited])


def _surface_post_mortems(
    add: Any, repo_root: Path, sessions_dir: Path, dead_records: list[Any]
) -> None:
    from .attempt_refs import list_attempt_refs
    from .post_mortem import read_post_mortem

    issue_numbers = sorted({record.issue_number for record in dead_records})
    lines: list[str] = []
    for issue_number in issue_numbers:
        post_mortem = read_post_mortem(sessions_dir, issue_number)
        attempt_refs = list_attempt_refs(repo_root, issue_number)
        if post_mortem is None and not attempt_refs:
            continue
        parts = [f"issue #{issue_number}"]
        if post_mortem is not None:
            if post_mortem.failure_kind:
                parts.append(f"failure_kind={post_mortem.failure_kind}")
            if post_mortem.terminal_tool:
                parts.append(f"terminal_tool={post_mortem.terminal_tool}")
            if post_mortem.terminal_reason:
                reason = post_mortem.terminal_reason.strip().splitlines()[0][:120]
                parts.append(f"reason={reason!r}")
            if not post_mortem.matched and post_mortem.extraction_error:
                parts.append(f"extraction_error={post_mortem.extraction_error}")
        if attempt_refs:
            parts.append(f"attempt_refs={list(attempt_refs)}")
        lines.append(" ".join(parts))

    if lines:
        add(
            "dead session post-mortems",
            True,
            "; ".join(lines),
            severity="warning",
        )


def _surface_in_progress_corroboration(
    add: Any, repo_root: Path, config: OrchestratorConfig, *, now: datetime.datetime | None
) -> None:
    from datetime import UTC

    from .worker import classify_worker_health, iter_workers, real_activity_probe_for

    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    if not sessions_dir.is_dir():
        return

    resolved_now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    dt_now = resolved_now if resolved_now.tzinfo is not None else resolved_now.replace(tzinfo=UTC)

    alive_polling: list[str] = []
    stalled: list[str] = []
    healthy_fresh_log: list[str] = []
    for view in iter_workers(sessions_dir):
        if not view.is_alive():
            continue
        probe = real_activity_probe_for(view, config, dt_now)
        health = classify_worker_health(view, config, dt_now, probe)
        latest_ts = probe.latest_timestamp
        latest_iso = latest_ts.isoformat() if latest_ts is not None else "none"
        latest_src = probe.latest_source or "no source"
        fresh = probe.is_fresh(config.watchdog.stall_minutes)
        log_stale = _log_mtime_is_stale(view, config.watchdog.stall_minutes, dt_now)
        tag = f"issue #{view.issue_number} (pid={view.pid}, health={health.value}, "
        tag += f"corroboration={latest_iso} via {latest_src}, fresh={fresh})"
        if health.value in ("stalled", "dead"):
            stalled.append(tag)
        elif log_stale and fresh:
            alive_polling.append(tag)
        else:
            healthy_fresh_log.append(tag)

    parts: list[str] = []
    if alive_polling:
        parts.append(f"alive-but-polling ({len(alive_polling)}): " + "; ".join(alive_polling))
    if stalled:
        parts.append(f"stalled/dead ({len(stalled)}): " + "; ".join(stalled))
    if healthy_fresh_log:
        parts.append(f"healthy ({len(healthy_fresh_log)})")
    detail = "; ".join(parts) if parts else f"no in-progress workers in {sessions_dir}"

    add(
        "in-progress worker corroboration",
        not stalled,
        detail,
        severity="warning",
    )


def _log_mtime_is_stale(view: Any, stall_minutes: int, now: datetime.datetime) -> bool:
    from datetime import timedelta

    stat_result = view.log_stat()
    if stat_result is None:
        return False
    log_mtime = datetime.datetime.fromtimestamp(stat_result.st_mtime, tz=datetime.timezone.utc)
    return (now - log_mtime) > timedelta(minutes=stall_minutes)


def _check_provenance_refusal_streak(add: Any, fleet_dir_override: str | None = None) -> None:
    state_dir = fleet_dir(override=fleet_dir_override)
    path = state_dir / REFUSAL_STATE_FILENAME
    streak = load_refusal_streak(state_dir)

    if streak is None:
        add(
            "ci_fleet provenance",
            True,
            f"{path} exists but did not parse — read as no recorded streak"
            if path.exists()
            else f"no recorded refusal streak ({path} absent)",
        )
        return

    if streak.escalated:
        add(
            "ci_fleet provenance",
            False,
            f"refusal streak escalated: status={streak.status}, "
            f"consecutive={streak.consecutive}, first_seen={streak.first_seen}, "
            f"last_seen={streak.last_seen} — {streak.detail} (issue #1753)",
            severity="warning",
        )
        return

    add(
        "ci_fleet provenance",
        True,
        f"streak below the escalation threshold: status={streak.status}, "
        f"consecutive={streak.consecutive}, last_seen={streak.last_seen}",
    )


def _check_fleet_dir_virtualization(add: Any, fleet_dir_override: str | None = None) -> None:
    findings = fleet_dir_virtualization(override=fleet_dir_override)
    if not findings:
        return
    pairs: list[tuple[Path, Path]] = [findings] if isinstance(findings, tuple) else list(findings)
    state_file_names = frozenset({layout.FLEET_REGISTRY_FILENAME, layout.GLOBAL_CONFIG_FILENAME})
    for literal, resolved in pairs:
        add(
            "fleet dir virtualization",
            False,
            f"fleet {'file' if literal.name in state_file_names else 'dir'} "
            f"{literal} resolves to {resolved} — host-wide state written here "
            f"is invisible to scheduled tasks and daemons reading the same "
            f"path string: the first write forks a private copy they will "
            f"never see (this is the exact shape of the #590 failure). "
            f"Daemon-visible state must be written via a non-redirected route "
            f"(e.g. a UNC path).",
            severity=("error" if literal.name in state_file_names else "warning"),
        )


def _check_fleet_supervisor(add: Any, fleet_dir_override: str | None = None) -> None:
    registry = read_fleet_registry(fleet_dir_override)
    if not registry.repos:
        return

    fleet_lock_path = layout.fleet_supervisor_lock_path(override=fleet_dir_override)
    if fleet_lock_path.exists():
        fleet_lock = try_acquire_supervisor_lock(fleet_lock_path)
        if fleet_lock is None:
            add("fleet supervisor", True, "fleet supervisor appears to be running")
            return
        fleet_lock.release()

    supervised_repo_keys: list[str] = []
    unsupervised_repo_keys: list[str] = []
    unreachable_repo_keys: list[str] = []
    for repo in registry.repos:
        state_dir = repo.state_dir
        if state_dir is None:
            unsupervised_repo_keys.append(repo.key)
            continue
        if not state_dir.exists():
            unreachable_repo_keys.append(repo.key)
            continue
        repo_lock_path = layout.supervisor_lock_path(state_dir)
        if repo_lock_path.exists():
            repo_lock = try_acquire_supervisor_lock(repo_lock_path)
            if repo_lock is None:
                supervised_repo_keys.append(repo.key)
            else:
                repo_lock.release()
                unsupervised_repo_keys.append(repo.key)
        else:
            unsupervised_repo_keys.append(repo.key)

    parts: list[str] = []
    if supervised_repo_keys:
        parts.append(f"supervised={len(supervised_repo_keys)} ({', '.join(supervised_repo_keys)})")
    if unsupervised_repo_keys:
        parts.append(
            f"unsupervised={len(unsupervised_repo_keys)} ({', '.join(unsupervised_repo_keys)})"
        )
    if unreachable_repo_keys:
        parts.append(
            f"unreachable={len(unreachable_repo_keys)} ({', '.join(unreachable_repo_keys)})"
        )

    if not unsupervised_repo_keys:
        detail = "fleet supervisor appears to be running"
        if supervised_repo_keys:
            detail += f" for all {', '.join(supervised_repo_keys)}"
        if unreachable_repo_keys:
            detail += f"; {len(unreachable_repo_keys)} repo(s) have no reachable state_dir"
        add("fleet supervisor", True, detail)
        return

    detail = (
        f"{len(registry.repos)} repo(s) registered in fleet.json; "
        "fleet supervisor not running; " + ", ".join(parts)
    )
    if supervised_repo_keys:
        detail += (
            "; run `charlie fleet supervise` for continuous operation or schedule "
            "`charlie fleet bash-rats` for the unsupervised repo(s)"
        )
    else:
        detail += (
            "; run `charlie fleet supervise` for continuous operation or schedule "
            "`charlie fleet bash-rats`"
        )

    add(
        "fleet supervisor",
        False,
        detail,
        severity="warning",
    )


_FOREMAN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
_FOREMAN_STATES = frozenset({"active", "paused", "degraded", "faulted", "done"})
_FOREMAN_ITEM_KINDS = frozenset({"decision", "permission", "report"})
_FOREMAN_CHARTER_FILENAME = "charter.yaml"
_FOREMAN_STATE_FILENAME = "state.json"
_FOREMAN_ITEMS_FILENAME = "items.json"


def _check_foremen(add: Any, fleet_dir_override: str | None = None) -> None:
    foremen_root = fleet_dir(override=fleet_dir_override) / layout.FOREMEN_DIRNAME
    try:
        foremen = sorted(
            entry
            for entry in foremen_root.iterdir()
            if entry.is_dir() and _FOREMAN_NAME_RE.fullmatch(entry.name)
        )
    except OSError:
        return
    if not foremen:
        return

    registry = read_fleet_registry(fleet_dir_override)
    registered = {repo.key for repo in registry.repos} | set(registry.malformed_keys)

    for fdir in foremen:
        problems: list[str] = []

        charter_path = fdir / _FOREMAN_CHARTER_FILENAME
        try:
            charter = yaml.safe_load(charter_path.read_text(encoding="utf-8"))
        except OSError as exc:
            problems.append(f"{_FOREMAN_CHARTER_FILENAME}: unreadable: {exc}")
            charter = None
        except yaml.YAMLError as exc:
            problems.append(f"{_FOREMAN_CHARTER_FILENAME}: not yaml: {exc}")
            charter = None
        if charter is not None:
            if not isinstance(charter, dict):
                problems.append(f"{_FOREMAN_CHARTER_FILENAME}: top-level is not a mapping")
            else:
                charter_name = charter.get("name")
                if charter_name != fdir.name:
                    problems.append(
                        f"{_FOREMAN_CHARTER_FILENAME}: name {charter_name!r} "
                        f"does not match directory {fdir.name!r}"
                    )
                repos = charter.get("repos")
                if not isinstance(repos, list) or len(repos) != 1 or not isinstance(repos[0], str):
                    problems.append(
                        f"{_FOREMAN_CHARTER_FILENAME}: repos must be exactly one "
                        f"fleet registry key, got {repos!r}"
                    )
                elif repos[0] not in registered:
                    problems.append(
                        f"{_FOREMAN_CHARTER_FILENAME}: repos[0] {repos[0]!r} is not a "
                        "registered repo in fleet.json"
                    )

        state_path = fdir / _FOREMAN_STATE_FILENAME
        try:
            fstate = json.loads(state_path.read_text(encoding="utf-8"))
        except OSError as exc:
            problems.append(f"{_FOREMAN_STATE_FILENAME}: unreadable: {exc}")
            fstate = None
        except json.JSONDecodeError as exc:
            problems.append(f"{_FOREMAN_STATE_FILENAME}: corrupt: {exc}")
            fstate = None
        if fstate is not None:
            if not isinstance(fstate, dict):
                problems.append(f"{_FOREMAN_STATE_FILENAME}: top-level is not a mapping")
            elif fstate.get("state") not in _FOREMAN_STATES:
                problems.append(
                    f"{_FOREMAN_STATE_FILENAME}: state {fstate.get('state')!r} "
                    f"not one of {sorted(_FOREMAN_STATES)}"
                )

        items_path = fdir / _FOREMAN_ITEMS_FILENAME
        if items_path.exists():
            try:
                items_raw = json.loads(items_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                problems.append(f"{_FOREMAN_ITEMS_FILENAME}: unreadable or corrupt: {exc}")
            else:
                records = (
                    items_raw.get("items")
                    if isinstance(items_raw, dict)
                    else items_raw
                    if isinstance(items_raw, list)
                    else None
                )
                if not isinstance(records, list):
                    problems.append(f"{_FOREMAN_ITEMS_FILENAME}: 'items' is not a list")
                else:
                    bad = sum(
                        1
                        for r in records
                        if not isinstance(r, dict)
                        or not isinstance(r.get("id"), str)
                        or r.get("kind") not in _FOREMAN_ITEM_KINDS
                    )
                    if bad:
                        problems.append(
                            f"{_FOREMAN_ITEMS_FILENAME}: {bad} record(s) failed to decode"
                        )

        if problems:
            add(
                f"foreman {fdir.name}",
                False,
                f"{fdir}: " + "; ".join(problems),
            )
        else:
            add(
                f"foreman {fdir.name}",
                True,
                "charter, state, and items decode; repo registered",
            )


def _validate_gh_field_lists(add: Any, gh: GitHubLike) -> None:
    def _find_pr_number() -> tuple[int | None, str | None]:
        try:
            result = gh.run(
                ["pr", "list", "--state", "all", "--limit", "1", "--json", PROBE_NUMBER_FIELDS],
                json_output=True,
            )
            if result and isinstance(result, list) and result:
                return result[0].get("number"), None
        except GitHubError as exc:
            return None, str(exc)
        return None, None

    def _find_issue_number() -> tuple[int | None, str | None]:
        try:
            result = gh.run(
                ["issue", "list", "--state", "all", "--limit", "1", "--json", PROBE_NUMBER_FIELDS],
                json_output=True,
            )
            if result and isinstance(result, list) and result:
                return result[0].get("number"), None
        except GitHubError as exc:
            return None, str(exc)
        return None, None

    pr_number, pr_lookup_error = _find_pr_number()
    issue_number, issue_lookup_error = _find_issue_number()

    field_lists = {
        "ISSUE_LIST_FIELDS": (
            ["issue", "list", "--state", "open", "--limit", "1"],
            ISSUE_LIST_FIELDS,
        ),
        "ISSUE_VIEW_FIELDS": (
            ["issue", "view", str(issue_number)] if issue_number else None,
            ISSUE_VIEW_FIELDS,
        ),
        "PR_LIST_FIELDS": (["pr", "list", "--state", "open", "--limit", "1"], PR_LIST_FIELDS),
        "PR_VIEW_FIELDS": (
            ["pr", "view", str(pr_number)] if pr_number else None,
            PR_VIEW_FIELDS,
        ),
        "PR_CHECKS_FIELDS": (
            ["pr", "checks", str(pr_number)] if pr_number else None,
            PR_CHECKS_FIELDS,
        ),
        "LABEL_LIST_FIELDS": (["label", "list", "--limit", "1"], LABEL_LIST_FIELDS),
        "RECONCILE_PR_FIELDS": (
            ["pr", "list", "--state", "all", "--limit", "1"],
            RECONCILE_PR_FIELDS,
        ),
        "RECONCILE_ISSUE_FIELDS": (
            ["issue", "list", "--state", "open", "--limit", "1"],
            RECONCILE_ISSUE_FIELDS,
        ),
    }

    for list_name, (base_cmd, fields) in field_lists.items():
        if base_cmd is None:
            lookup_error = (
                issue_lookup_error if list_name == "ISSUE_VIEW_FIELDS" else pr_lookup_error
            )
            if lookup_error is not None:
                add(
                    f"gh field list: {list_name}",
                    False,
                    f"probe failed (could not find a target to probe): {lookup_error}",
                )
            elif list_name in ("ISSUE_VIEW_FIELDS",):
                add(
                    f"gh field list: {list_name}",
                    True,
                    "skipped (no issue available to probe)",
                    severity="warning",
                )
            elif list_name in ("PR_VIEW_FIELDS", "PR_CHECKS_FIELDS"):
                add(
                    f"gh field list: {list_name}",
                    True,
                    "skipped (no PR available to probe)",
                    severity="warning",
                )
            continue

        cmd = [*base_cmd, "--json", fields]
        try:
            if list_name == "LABEL_LIST_FIELDS":
                gh.label_list()
            else:
                gh.run(cmd, json_output=True)
            add(f"gh field list: {list_name}", True, f"valid ({len(fields.split(','))} fields)")
        except GitHubError as exc:
            error_msg = str(exc)
            is_field_error = any(
                phrase in error_msg
                for phrase in (
                    "doesn't exist on type",
                    "unknown --json field",
                    "unknown run field",
                    "Unknown JSON field:",
                    "invalid JSON field:",
                    "invalid field",
                )
            )

            if is_field_error:
                add(
                    f"gh field list: {list_name}",
                    False,
                    f"invalid field(s): {error_msg}",
                )
            else:
                add(
                    f"gh field list: {list_name}",
                    False,
                    f"probe failed (not a field error): {error_msg}",
                )


def _check_state_dir_split_brain(add: Any, repo_root: Path, paths: RuntimePaths) -> None:
    default_root = layout.default_state_root(repo_root)
    if paths.root == default_root:
        return

    residue: list[str] = []

    default_state_file = layout.state_file_path(default_root)
    if default_state_file.exists():
        residue.append(layout.STATE_FILENAME)

    default_worktrees = layout.worktrees_dir(default_root)
    if default_worktrees.is_dir():
        worktree_count = sum(1 for _ in default_worktrees.iterdir())
        if worktree_count:
            residue.append(f"{layout.WORKTREES_DIRNAME}/ ({worktree_count} entries)")

    default_events_db = _db_path(default_state_file)
    if default_events_db.exists() and default_events_db.stat().st_size > 0:
        residue.append("events.db")

    if not residue:
        return

    add(
        "state dir split-brain",
        False,
        f"configured state_dir is {paths.root}, but the default tree "
        f"{default_root} still contains {', '.join(residue)} — some subsystem "
        f"is writing there while the rest of the orchestrator uses the "
        f"configured tree (issue #712); nothing currently cleans up "
        f"{default_root}, so this residue only grows",
        severity="warning",
    )


def _check_worktrees_root_agreement(
    add: Any, repo_root: Path, paths: RuntimePaths, config: OrchestratorConfig
) -> None:
    resolved = resolved_layout(config, repo_root)
    detail = f"{resolved.worktrees} (dispatch and `worktree-clean` both resolve here)"
    status = resolved.worker_io
    if status.io is not None:
        detail += f"; on the host I/O volume {status.io.drive}, uv cache {status.io.uv_cache}"
    elif status.note:
        detail += f"; host I/O not in use: {status.note}"
    legacy = resolved.sweep_roots()[1:]
    if legacy:
        entries = sum(1 for _ in legacy[0].iterdir())
        detail += f"; legacy root {legacy[0]} still swept ({entries} entries)"
    add("worktrees root", True, detail)


_LANE_FAILURE_LOOKBACK_HOURS = 24


def _check_recent_lane_failures(add: Any, paths: RuntimePaths) -> None:
    cutoff = (
        (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=_LANE_FAILURE_LOOKBACK_HOURS)
        )
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    events = query_events(paths.state_file, kind="fleet_pass_config_error", since=cutoff, limit=5)
    if not events:
        return
    latest = events[-1]
    payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
    add(
        "recent lane failures",
        False,
        f"{len(events)} fleet-pass lane failure(s) in the last "
        f"{_LANE_FAILURE_LOOKBACK_HOURS}h, most recent at {latest.get('ts')}: "
        f"{payload.get('error')}",
        severity="warning",
    )


_GIT_NETWORK_RETRY_LOOKBACK_HOURS = 24


def _check_git_network_retries(add: Any, paths: RuntimePaths) -> None:
    cutoff = (
        (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=_GIT_NETWORK_RETRY_LOOKBACK_HOURS)
        )
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    state_paths = {paths.state_file, _self_deploy_state_path(orchestrator_root())}
    events: list[dict[str, Any]] = []
    for state_path in state_paths:
        events.extend(query_events(state_path, kind="git_network_retry", since=cutoff))
    if not events:
        return

    def _is_exhausted(event: dict[str, Any]) -> bool:
        payload = event.get("payload")
        return isinstance(payload, dict) and payload.get("ok") is False

    exhausted = [event for event in events if _is_exhausted(event)]
    if exhausted:
        latest = exhausted[-1]
        payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
        add(
            "git network retries",
            False,
            f"{len(exhausted)} of {len(events)} git_network_retry event(s) in the last "
            f"{_GIT_NETWORK_RETRY_LOOKBACK_HOURS}h exhausted retries (blip outlasted the "
            f"backoff budget), most recent site={payload.get('site')} "
            f"attempts={payload.get('attempts')} at {latest.get('ts')}",
            severity="warning",
        )
    else:
        add(
            "git network retries",
            True,
            f"{len(events)} git_network_retry event(s) in the last "
            f"{_GIT_NETWORK_RETRY_LOOKBACK_HOURS}h, all recovered",
        )


def run_doctor(
    repo_root: Path,
    paths: RuntimePaths,
    config: OrchestratorConfig,
    config_path: Path | None,
    gh: GitHubLike,
    *,
    adapter_probe: bool = False,
    live: bool = False,
    fleet_dir_override: str | None = None,
    now: datetime.datetime | None = None,
) -> tuple[bool, list[DoctorCheck]]:
    checks: list[DoctorCheck] = []

    resolved_now = now if now is not None else datetime.datetime.now(datetime.timezone.utc)

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        checks.append(DoctorCheck(name=name, ok=ok, detail=detail, severity=severity))

    publishes_prs = publishes_pull_requests(gh)

    if publishes_prs:
        gh_path = shutil.which("gh")
        add(
            "gh on PATH",
            gh_path is not None,
            gh_path or "GitHub CLI `gh` not found on PATH",
        )
        if gh_path:
            try:
                gh.run(["auth", "status"])
                add("gh auth", True, "authenticated")
            except GitHubError as exc:
                add("gh auth", False, str(exc))
    else:
        add(
            "gh on PATH",
            True,
            "not applicable — this backend has no GitHub remote and never runs `gh`",
            severity="warning",
        )
        add(
            "gh auth",
            True,
            "not applicable — no `gh` to authenticate",
            severity="warning",
        )

    if config_path is None:
        add(
            "config file",
            False,
            "no orchestrator.config.yaml found at the repo root — running on package "
            "defaults (required_checks is empty; see examples/)",
            severity="warning",
        )
    else:
        add("config file", True, str(config_path))

    if publishes_prs:
        if config.auto_merge.enabled and not config.auto_merge.required_checks:
            add(
                "required checks configured",
                False,
                "auto_merge.enabled is true but required_checks is empty — merge-ready "
                "would gate on the review decision alone",
            )
        else:
            add(
                "required checks configured",
                True,
                f"{len(config.auto_merge.required_checks)} required check(s)",
            )
    else:
        add(
            "required checks configured",
            True,
            "not applicable — no pull requests means no merge gate"
            + (
                "; auto_merge settings are inert on this backend"
                if (config.auto_merge.enabled or config.auto_merge.required_checks)
                else ""
            ),
            severity="warning",
        )

    job_names = workflow_job_names(repo_root)
    job_matrix_flags = workflow_job_matrix_flags(repo_root)
    dynamic_check_sources = scan_dynamic_check_sources(repo_root)
    if publishes_prs and config.auto_merge.required_checks:
        if job_names:
            for required in config.auto_merge.required_checks:
                kind = _check_name_match_kind(required, job_names)
                if kind is None:
                    if dynamic_check_sources:
                        add(
                            f"check name: {required}",
                            False,
                            "no static job name in .github/workflows/ matches this "
                            f"(found: {sorted(job_names)}), but "
                            f"{dynamic_check_sources.describe()} -- doctor cannot verify "
                            "this name statically; confirm it against a real PR's check runs",
                            severity="warning",
                        )
                    else:
                        add(
                            f"check name: {required}",
                            False,
                            f"no job in .github/workflows/ reports this name; found: {sorted(job_names)}",
                        )
                elif kind == "exact":
                    add(f"check name: {required}", True, "matches a workflow job")
                else:
                    bases = _tolerance_match_base_names(required, job_names)
                    matched_has_matrix = any(job_matrix_flags.get(base, False) for base in bases)
                    if matched_has_matrix:
                        add(
                            f"check name: {required}",
                            True,
                            "matches a workflow job via matrix-suffix tolerance "
                            "(matched job has strategy.matrix)",
                        )
                    else:
                        add(
                            f"check name: {required}",
                            False,
                            "matches a workflow job only via matrix-suffix tolerance, "
                            "but the matched job has no strategy.matrix -- "
                            "the exact-match merge gate (checks.py) would report this "
                            "required check as missing forever",
                        )
        else:
            add(
                "workflow files",
                False,
                "required_checks configured but no parseable .github/workflows/*.yml found",
                severity="warning",
            )

    _check_triage_label_map(add, repo_root, config)
    _check_aviator_required_checks(add, repo_root, config)

    if publishes_prs:
        try:
            live_labels = {
                str(item.get("name") or "") for item in gh.label_list() if isinstance(item, dict)
            }
            missing = [label for label in config.labels.all if label not in live_labels]
            add(
                "github labels",
                not missing,
                "all orchestration labels exist"
                if not missing
                else f"missing labels {missing} — run `bootstrap-labels`",
            )
        except GitHubError as exc:
            add("github labels", False, f"could not list labels: {exc}", severity="warning")
    else:
        add(
            "github labels",
            True,
            "not applicable — file-backed issues carry free-form frontmatter "
            "labels; there is no label registry to bootstrap",
            severity="warning",
        )

    if not publishes_prs:
        _check_local_issue_backend(add, gh, repo_root, paths, config)

    if not paths.state_file.exists():
        add("state file", True, f"{paths.state_file} (not yet created)")
    else:
        try:
            raw_state = json.loads(paths.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw_state, dict):
                raise ValueError("state file is not a JSON object")
            add(
                "state file",
                True,
                f"{paths.state_file} (issues: {len(raw_state.get('issues', {}))}, "
                f"prs: {len(raw_state.get('prs', {}))})",
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            add("state file", False, f"{paths.state_file}: {exc}")

    corrupt_files = sorted(paths.state_file.parent.glob(f"{paths.state_file.name}.corrupt-*"))
    if corrupt_files:
        names = ", ".join(p.name for p in corrupt_files)
        add(
            "state file quarantine",
            False,
            f"{len(corrupt_files)} quarantined corrupt state file(s) in "
            f"{paths.state_file.parent}: {names}",
            severity="warning",
        )

    if config.worker.harness == "command" and not config.devin.dispatch_command:
        add("dispatch adapter", False, "adapter is `command` but dispatch_command is empty")
    else:
        add("dispatch adapter", True, config.worker.harness)

    devin_entry = next((e for e in config.worker.chain if e.harness == "devin-shell"), None)
    if devin_entry is not None:
        if devin_entry.model:
            add(
                "devin-shell worker model",
                True,
                f"config-driven: {devin_entry.model}",
            )
        else:
            add(
                "devin-shell worker model",
                True,
                "CLI default (no worker.model configured)",
                severity="warning",
            )

    if (
        any(e.harness == "claude-code" for e in config.worker.chain)
        and config.claude_code.venv_source
    ):
        venv = Path(config.claude_code.venv_source)
        if not venv.is_absolute():
            venv = repo_root / venv
        add(
            "claude-code venv source",
            venv.is_dir(),
            str(venv)
            if venv.is_dir()
            else f"claude_code.venv_source does not exist: {venv} "
            "(set it to null to disable venv sharing)",
        )

    cross_family_status = "yes" if config.worker.model != config.reviewer.model else "no"
    worker_chain = " -> ".join(
        f"harness={entry.harness} model={entry.model or '(CLI default)'}"
        for entry in config.worker.chain
    )
    add(
        "role config",
        True,
        f"worker: {worker_chain} | "
        f"reviewer: harness={config.reviewer.harness} model={config.reviewer.model or '(CLI default)'} | "
        f"cross-family: {cross_family_status}",
    )

    _probe_api_worker(add, paths, config, now=resolved_now)
    _check_claude_worker_permissions(add, repo_root, config)

    if adapter_probe:
        _probe_adapter(add, repo_root, config)
        _surface_sessions(add, repo_root, config)
        _surface_in_progress_corroboration(add, repo_root, config, now=resolved_now)

    if live:
        if publishes_prs:
            _validate_gh_field_lists(add, gh)
        else:
            add(
                "gh field lists",
                True,
                "skipped — this backend has no `gh` to probe",
                severity="warning",
            )

    if publishes_prs:
        has_review_to_verdict_path = config.review_dispatch.enabled or config.rescue.enabled
        add(
            "review-to-verdict path",
            has_review_to_verdict_path,
            "ok"
            if has_review_to_verdict_path
            else (
                "review_dispatch.enabled and rescue.enabled are both "
                "false: no automated path from review to verdict; PRs accumulate "
                "in reviewing with valid reports and no decision"
            ),
        )
    else:
        add(
            "review-to-verdict path",
            True,
            "not applicable — no pull requests; completed work is parked on its "
            "branch under the review-ready label for a human to merge",
            severity="warning",
        )

    resolved_dirs = prompt_override_dirs(config, repo_root)
    search_dirs: tuple[Path, ...] = ()
    if resolved_dirs:
        override = resolved_dirs[0]
        if override.is_dir():
            search_dirs = resolved_dirs
            add("prompts dir", True, str(override))
        else:
            add("prompts dir", False, f"runtime.prompts_dir does not exist: {override}")
    template = config.dispatch.worker_template
    template_path = resolve_template(template, search_dirs)
    add(
        f"worker template: {template}",
        template_path.is_file(),
        str(template_path) if template_path.is_file() else f"not found: {template_path}",
    )

    _check_state_dir_split_brain(add, repo_root, paths)
    _check_worktrees_root_agreement(add, repo_root, paths, config)

    _check_fleet_supervisor(add, fleet_dir_override=fleet_dir_override)

    _check_fleet_dir_virtualization(add, fleet_dir_override=fleet_dir_override)

    _check_runner_allocation(add, config, fleet_dir_override=fleet_dir_override, now=resolved_now)

    _check_provenance_refusal_streak(add, fleet_dir_override=fleet_dir_override)

    _check_foremen(add, fleet_dir_override=fleet_dir_override)

    _check_recent_lane_failures(add, paths)

    _check_git_network_retries(add, paths)

    _check_cross_repo_escalations(add, paths)

    _check_sync_starvation(add, _self_deploy_state_path(orchestrator_root()))

    hard_failures = [check for check in checks if not check.ok and check.severity == "error"]
    return (not hard_failures, checks)
