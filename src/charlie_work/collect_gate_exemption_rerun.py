"""Stale Collect-only gate failures waived by a later operator exemption label.

The gate reads the exemption label when its job executes. A failed run that
started before the label was applied is therefore evidence about an older
repository state, not about the current one. This module is the single
decision/apply seam for that case at review()'s janitor CI-failure gate: it
requests the run's failed jobs once per head and label application, excludes
the stale check from that pass while the re-run is pending, and otherwise
leaves the ordinary CI-failure path untouched.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .checks import _run_id_from_link, summarize_checks
from .collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME
from .github import label_names
from .host.clock import format_utc
from .infra_rerun_refusal import is_rerun_already_running
from .iso_timestamp import parse_iso_timestamp
from .state import load_state, state_lock

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .github import GitHubLike
    from .write_gate import WriteGate

COLLECT_GATE_EXEMPTION_RERUN_TRIGGERED = "collect_gate_exemption_rerun_triggered"
COLLECT_GATE_EXEMPTION_RERUN_FAILED = "collect_gate_exemption_rerun_failed"
COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY = "collect_gate_exemption_reruns"


@dataclass(frozen=True)
class CollectGateExemptionRerunPlan:
    """How the stale exempted gate should shape this review pass."""

    suppress_check: bool = False
    triggered: bool = False
    in_progress: bool = False
    run_id: int | None = None
    label_applied_at: str | None = None
    checks: list[dict[str, Any]] | None = None
    janitor_config: OrchestratorConfig | None = None


def _stamp_key(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def latest_label_application(events: list[dict[str, Any]], label: str) -> datetime | None:
    """Latest ``labeled`` timeline event for *label*, or None when absent/unparseable."""
    matches: list[datetime] = []
    for event in events:
        if not isinstance(event, dict) or event.get("event") != "labeled":
            continue
        event_label = event.get("label")
        if not isinstance(event_label, dict) or event_label.get("name") != label:
            continue
        created = parse_iso_timestamp(event.get("created_at"))
        if created is not None:
            matches.append(created)
    return max(matches) if matches else None


def _failed_gate_run_id(checks: list[dict[str, Any]], required: tuple[str, ...]) -> int | None:
    summary = summarize_checks(checks, required)
    if COLLECT_ONLY_GATE_CHECK_NAME not in summary.failed:
        return None
    run_ids: set[int] = set()
    for check in checks:
        if str(check.get("name") or "") != COLLECT_ONLY_GATE_CHECK_NAME:
            continue
        run_id = check.get("runId")
        if not isinstance(run_id, int):
            run_id = _run_id_from_link(check.get("link"))
        if isinstance(run_id, int):
            run_ids.add(run_id)
    return min(run_ids) if run_ids else None


def _run_by_id(runs: list[dict[str, Any]] | None, run_id: int) -> dict[str, Any] | None:
    if runs is None:
        return None
    for run in runs:
        if not isinstance(run, dict):
            continue
        try:
            if int(run.get("id")) == run_id:
                return run
        except (TypeError, ValueError):
            continue
    return None


def _has_requested(pr_state: dict[str, Any], head_sha: str, label_key: str) -> bool:
    reruns = pr_state.get(COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY)
    if not isinstance(reruns, dict):
        return False
    head_reruns = reruns.get(head_sha)
    return isinstance(head_reruns, dict) and label_key in head_reruns


def _record_requested(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    run_id: int,
    label: str,
    label_key: str,
    requested_at: datetime,
) -> None:
    """Persist the one-shot marker, the flake-debounce marker, and the audit event."""
    with state_lock(state_file):
        state = load_state(state_file)
        existing = state["prs"].get(str(pr_number), {})

        existing_reruns = existing.get(COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY) or {}
        reruns = dict(existing_reruns) if isinstance(existing_reruns, dict) else {}
        existing_head_reruns = reruns.get(head_sha) or {}
        head_reruns = dict(existing_head_reruns) if isinstance(existing_head_reruns, dict) else {}
        head_reruns[label_key] = {
            "run_id": run_id,
            "requested_at": format_utc(requested_at),
        }
        reruns[head_sha] = head_reruns

        existing_attempts = existing.get("check_rerun_attempts") or {}
        existing_head = (
            existing_attempts.get(head_sha) if isinstance(existing_attempts, dict) else None
        )
        current_head = dict(existing_head) if isinstance(existing_head, dict) else {}
        prior_ids: set[int] = set()
        for raw_id in current_head.get(COLLECT_ONLY_GATE_CHECK_NAME) or []:
            try:
                prior_ids.add(int(raw_id))
            except (TypeError, ValueError):
                continue
        current_head[COLLECT_ONLY_GATE_CHECK_NAME] = sorted(prior_ids | {run_id})

        state["prs"][str(pr_number)] = {
            **existing,
            "number": pr_number,
            "issue_number": issue_number,
            COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY: reruns,
            "check_rerun_attempts": {head_sha: current_head},
        }
        state = write_gate.append_event(
            state,
            COLLECT_GATE_EXEMPTION_RERUN_TRIGGERED,
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "run_id": run_id,
                "head_sha": head_sha,
                "label": label,
                "label_applied_at": label_key,
                "check_name": COLLECT_ONLY_GATE_CHECK_NAME,
            },
        )
        write_gate.save_state(state)


def _record_failure(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    run_id: int,
    error: str,
) -> None:
    with state_lock(state_file):
        state = load_state(state_file)
        state = write_gate.append_event(
            state,
            # event-consumer: audit-only -- the ordinary CI failure remains the actionable path;
            # this records why the exemption re-run itself was not started
            COLLECT_GATE_EXEMPTION_RERUN_FAILED,
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "run_id": run_id,
                "head_sha": head_sha,
                "error": error,
            },
        )
        write_gate.save_state(state)


def _suppressing_config(
    config: OrchestratorConfig, checks: list[dict[str, Any]]
) -> tuple[OrchestratorConfig, list[dict[str, Any]]]:
    """The janitor input with the stale gate check and requirement removed."""
    auto_merge = replace(
        config.auto_merge,
        required_checks=tuple(
            name
            for name in config.auto_merge.required_checks
            if name != COLLECT_ONLY_GATE_CHECK_NAME
        ),
    )
    filtered = [
        check for check in checks if str(check.get("name") or "") != COLLECT_ONLY_GATE_CHECK_NAME
    ]
    return replace(config, auto_merge=auto_merge), filtered


def prepare_collect_gate_exemption_rerun(
    *,
    config: OrchestratorConfig,
    state_file: Path,
    write_gate: WriteGate,
    gh: GitHubLike,
    pr: dict[str, Any],
    pr_number: int,
    issue_number: int | None,
    checks: list[dict[str, Any]] | None,
    pr_state: dict[str, Any] | None,
    now: datetime,
) -> CollectGateExemptionRerunPlan:
    """Classify and, when needed, act on a stale exempted Collect-only gate.

    Every fail-closed proof gap (no current label, no timeline event, no
    workflow-run start time, or a run that started after the label) returns the
    inactive plan, so the pre-existing flake/rework path is byte-for-byte in
    charge. A requested re-run is marked both in this feature's one-shot ledger
    and in ``check_rerun_attempts`` so the older flake debounce cannot spend a
    second rerun once the exemption re-run comes back red.
    """
    if checks is None or COLLECT_ONLY_GATE_CHECK_NAME not in config.auto_merge.required_checks:
        return CollectGateExemptionRerunPlan()
    run_id = _failed_gate_run_id(checks, config.auto_merge.required_checks)
    if run_id is None:
        return CollectGateExemptionRerunPlan()
    label = config.labels.collect_gate_exempt
    if label not in label_names(pr):
        return CollectGateExemptionRerunPlan()
    head_sha = str(pr.get("headRefOid") or "")
    if not head_sha:
        return CollectGateExemptionRerunPlan()

    events = gh.issue_timeline_events(pr_number)
    if events is None:
        return CollectGateExemptionRerunPlan()
    applied = latest_label_application(events, label)
    if applied is None:
        return CollectGateExemptionRerunPlan()
    label_key = _stamp_key(applied)

    runs = gh.workflow_runs_for_head(head_sha)
    run = _run_by_id(runs, run_id)
    already_requested = _has_requested(pr_state or {}, head_sha, label_key)
    if already_requested:
        # The check rollup commonly still shows the old failed job while the
        # re-run is underway. Keep the gate out of this pass only until the run
        # is terminal; a terminal red re-run then falls through as ordinary CI.
        if run is None or str(run.get("status") or "").lower() != "completed":
            janitor_config, filtered = _suppressing_config(config, checks)
            return CollectGateExemptionRerunPlan(
                suppress_check=True,
                in_progress=True,
                run_id=run_id,
                label_applied_at=label_key,
                checks=filtered,
                janitor_config=janitor_config,
            )
        return CollectGateExemptionRerunPlan()

    if run is None:
        return CollectGateExemptionRerunPlan()
    started = parse_iso_timestamp(run.get("run_started_at"))
    if started is None or started >= applied:
        return CollectGateExemptionRerunPlan()

    result = gh.workflow_run_command(run_id, "rerun_failed")
    if not result.ok:
        error = result.error or f"gh run rerun {run_id} exited {result.returncode}"
        _record_failure(
            state_file=state_file,
            write_gate=write_gate,
            pr_number=pr_number,
            issue_number=issue_number,
            head_sha=head_sha,
            run_id=run_id,
            error=error,
        )
        if is_rerun_already_running(error):
            janitor_config, filtered = _suppressing_config(config, checks)
            return CollectGateExemptionRerunPlan(
                suppress_check=True,
                in_progress=True,
                run_id=run_id,
                label_applied_at=label_key,
                checks=filtered,
                janitor_config=janitor_config,
            )
        return CollectGateExemptionRerunPlan()

    _record_requested(
        state_file=state_file,
        write_gate=write_gate,
        pr_number=pr_number,
        issue_number=issue_number,
        head_sha=head_sha,
        run_id=run_id,
        label=label,
        label_key=label_key,
        requested_at=now,
    )
    janitor_config, filtered = _suppressing_config(config, checks)
    return CollectGateExemptionRerunPlan(
        suppress_check=True,
        triggered=True,
        run_id=run_id,
        label_applied_at=label_key,
        checks=filtered,
        janitor_config=janitor_config,
    )
