from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import layout, role_quota_ledger
from .env_sanitize import sanitize_env
from .instrumentation import log_event
from .notify import emit_digest, harness_auth_alert_digest
from .role_selection import harness_auth_enabled
from .subprocess_runner import RunResult, run_captured

logger = logging.getLogger(__name__)

STAGE_A_TIMEOUT_SECONDS = 20

PROBE_KEY_PREFIX = "harness_auth:"

PROBE_DIRNAME = "harness_auth_probe"

_STATUS_ARGS: Mapping[str, tuple[str, ...]] = {"devin-shell": ("auth", "status")}

_STAGE_A_RED = re.compile(
    r"Not logged in|Authentication required:\s*invalid api key|"
    r"Failed to (?:load|fetch) team settings",
    re.IGNORECASE,
)


def probe_key(harness: str) -> str:
    return f"{PROBE_KEY_PREFIX}{harness}"


def _repo_from_worktree_path(worktree_path: str) -> str | None:
    parts = Path(worktree_path).parts
    for index in range(len(parts) - 1, 0, -1):
        if parts[index] != layout.WORKTREES_DIRNAME:
            continue
        for var_index in (index - 1, index - 2):
            if var_index >= 1 and parts[var_index] == ".var":
                return parts[var_index - 1] or None
        return parts[index - 1] or None
    return None


def session_repo_label(payload: Mapping[str, Any], sessions_dir: Path) -> str | None:
    worktree_path = payload.get("worktree_path")
    if isinstance(worktree_path, str) and worktree_path:
        label = _repo_from_worktree_path(worktree_path)
        if label is not None:
            return label
    parts = Path(sessions_dir).parts
    for index in range(len(parts) - 1, 0, -1):
        if parts[index] == ".var":
            return parts[index - 1] or None
    return None


def death_hook_fields(
    adapter_kind: str, log_path: Path, payload: Mapping[str, Any], sessions_dir: Path
) -> dict[str, str | None]:
    from . import adapter_fate_profile
    from .failure_classifier import harness_auth_evidence_from_log

    profile = adapter_fate_profile.profile_for(adapter_kind)
    if profile is None:
        return {}
    evidence = (
        harness_auth_evidence_from_log(
            log_path, profile.harness_auth_evidence, log_digest=profile.log_digest
        )
        if profile.harness_auth_evidence is not None
        else None
    )
    return {
        "harness": profile.harness,
        "evidence": evidence,
        "repo": session_repo_label(payload, sessions_dir),
    }


@dataclass(frozen=True)
class StageAResult:
    green: bool
    detail: str


def _status_command(harness: str, config: Any) -> list[str] | None:
    args = _STATUS_ARGS.get(harness)
    if args is None:
        return None
    from .devin_shell import DEFAULT_COMMAND_TEMPLATE

    configured = tuple(getattr(getattr(config, "devin", None), "shell_command", None) or ())
    return [(configured or DEFAULT_COMMAND_TEMPLATE)[0], *args]


def run_stage_a(
    harness: str,
    config: Any,
    *,
    fleet_dir_override: str | None = None,
    runner: Callable[..., RunResult] = run_captured,
) -> StageAResult:
    command = _status_command(harness, config)
    if command is None:
        return StageAResult(True, "no credential-status command declared; one real launch decides")
    from .fleet_paths import fleet_dir

    probe_root = fleet_dir(override=fleet_dir_override) / PROBE_DIRNAME
    tmp_dir = probe_root / "tmp"
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env = sanitize_env(probe_root, tmp_dir=tmp_dir, config=config)
    except OSError as exc:
        return StageAResult(False, f"could not prepare the probe environment: {exc}")
    result = runner(command, cwd=probe_root, timeout_seconds=STAGE_A_TIMEOUT_SECONDS, base_env=env)
    command_text = " ".join(command)
    if result.timed_out:
        return StageAResult(False, f"`{command_text}` timed out after {STAGE_A_TIMEOUT_SECONDS}s")
    if result.returncode is None:
        return StageAResult(False, f"`{command_text}` did not run: {result.error}")
    output = f"{result.stdout}\n{result.stderr}"
    match = _STAGE_A_RED.search(output)
    if match is not None:
        return StageAResult(False, f"`{command_text}` reports: {match.group(0)}")
    if result.returncode != 0:
        return StageAResult(False, f"`{command_text}` exited {result.returncode}")
    return StageAResult(True, f"`{command_text}` shows no auth error")


def decide_for_harness(
    harness: str, *, fleet_dir_override: str | None = None, now: datetime | None = None
) -> Any:
    from . import fleet_provider_throttle

    block = role_quota_ledger.read_harness_block(harness)
    if block is None or not block.episode_open:
        return None
    resolved_now = now if now is not None else datetime.now(UTC)
    if block.until > resolved_now or block.stage_a_green_at is None:
        return fleet_provider_throttle.ResumeDecision(
            "defer_throttled", throttled_until=block.until, harness_auth=True
        )
    key = probe_key(harness)
    gate = fleet_provider_throttle.decide_probe_gate(
        block.until, key, fleet_dir_override=fleet_dir_override, now=resolved_now
    )
    if gate.probe_survived:
        fleet_provider_throttle.note_probe_survived(
            key, fleet_dir_override=fleet_dir_override, now=resolved_now
        )
    return replace(
        gate,
        harness_auth=True,
        probe_survived=False,
        probe_keys=(key,) if gate.action == "admit_one" else (),
    )


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _affected(block: role_quota_ledger.HarnessBlock) -> dict[str, list[int]]:
    by_repo: dict[str, list[int]] = {}
    for repo, issue in block.affected:
        by_repo.setdefault(repo, []).append(issue)
    return {repo: sorted(issues) for repo, issues in sorted(by_repo.items())}


def _emit_blocked(
    block: role_quota_ledger.HarnessBlock, *, fleet_state_path: Path, notify_config: Any
) -> None:
    affected = _affected(block)
    payload = {
        "harness": block.harness,
        "evidence": block.evidence,
        "affected": affected,
        "affected_repos": sorted(affected),
        "affected_issues": sorted({n for issues in affected.values() for n in issues}),
        "next_probe_at": _iso(block.until),
        "consecutive_hits": block.consecutive_hits,
        "episode_started_at": _iso(block.episode_started_at) if block.episode_started_at else None,
    }
    try:
        # write-gate-exempt(issue=2810): fleet-level event on the fleet events.db, no repo write_gate receiver.
        log_event(  # event-consumer: audit-only -- the operator-facing signal is the notify digest sent beside it; the block itself is enforced from the quota ledger (role_selection / worker_launch_gate), pinned by tests/test_harness_auth_failure.py and tests/test_harness_auth_resume.py.
            fleet_state_path, "harness_auth_blocked", payload, level="error"
        )
    except Exception:  # noqa: BLE001 - an alert must never break the pass
        logger.warning("harness_auth_blocked event failed for %s", block.harness, exc_info=True)
    if notify_config is None:
        return
    try:
        emit_digest(
            notify_config,
            harness_auth_alert_digest(
                _iso(datetime.now(UTC)),
                block.harness,
                evidence=block.evidence,
                affected=affected,
                next_probe_at=_iso(block.until),
            ),
        )
    except Exception:  # noqa: BLE001 - sinks report failures as values, but never trust that
        logger.warning("harness_auth_blocked digest failed for %s", block.harness, exc_info=True)


def _emit_resumed(
    block: role_quota_ledger.HarnessBlock, *, fleet_state_path: Path, now: datetime
) -> None:
    started = block.episode_started_at
    payload = {
        "harness": block.harness,
        "affected": _affected(block),
        "episode_started_at": _iso(started) if started else None,
        "resumed_at": _iso(now),
        "blocked_seconds": int((now - started).total_seconds()) if started else None,
        "consecutive_hits": block.consecutive_hits,
    }
    try:
        # write-gate-exempt(issue=2810): fleet-level event on the fleet events.db, no repo write_gate receiver.
        log_event(  # event-consumer: audit-only -- closes the episode opened by harness_auth_blocked for the operator; the reopening itself is the ledger stamp (role_quota_ledger.mark_harness_resumed), pinned by tests/test_harness_auth_resume.py.
            fleet_state_path, "harness_auth_resumed", payload, level="info"
        )
    except Exception:  # noqa: BLE001 - an alert must never break the pass
        logger.warning("harness_auth_resumed event failed for %s", block.harness, exc_info=True)


def run_fleet_pass(
    config: Any,
    fleet_dir_override: str | None,
    notify_config: Any,
    dry_run: bool = False,
    *,
    now: datetime | None = None,
    stage_a: Callable[..., StageAResult] = run_stage_a,
) -> list[str]:
    if dry_run or config is None or not harness_auth_enabled(config):
        return []
    from . import fleet_provider_throttle
    from .fleet_paths import fleet_dir

    fleet_state_path = layout.state_file_path(fleet_dir(override=fleet_dir_override))
    resolved_now = (now if now is not None else datetime.now(UTC)).replace(microsecond=0)
    actions: list[str] = []
    for block in role_quota_ledger.list_harness_blocks():
        if not block.episode_open:
            continue
        harness = block.harness
        try:
            claimed = role_quota_ledger.claim_harness_alert(harness, now=resolved_now)
            if claimed is not None:
                _emit_blocked(
                    claimed, fleet_state_path=fleet_state_path, notify_config=notify_config
                )
                actions.append(f"{harness}:alerted")
                block = claimed
            if block.until > resolved_now:
                continue
            if block.stage_a_green_at is None:
                result = stage_a(harness, config, fleet_dir_override=fleet_dir_override)
                if result.green:
                    role_quota_ledger.mark_stage_a_green(harness, now=resolved_now)
                    actions.append(f"{harness}:stage_a_green")
                else:
                    role_quota_ledger.arm_harness_block(
                        harness,
                        base_window=role_quota_ledger.HARNESS_AUTH_BASE_WINDOW,
                        evidence=None,
                        source="harness_auth_stage_a",
                        now=resolved_now,
                        escalate=False,
                    )
                    logger.info("harness auth stage A red for %s: %s", harness, result.detail)
                    actions.append(f"{harness}:stage_a_red")
                continue
            key = probe_key(harness)
            gate = fleet_provider_throttle.decide_probe_gate(
                block.until, key, fleet_dir_override=fleet_dir_override, now=resolved_now
            )
            if gate.action != "open":
                continue
            if gate.probe_survived:
                fleet_provider_throttle.note_probe_survived(
                    key, fleet_dir_override=fleet_dir_override, now=resolved_now
                )
            resumed = role_quota_ledger.mark_harness_resumed(harness, now=resolved_now)
            if resumed is not None:
                _emit_resumed(resumed, fleet_state_path=fleet_state_path, now=resolved_now)
                actions.append(f"{harness}:resumed")
        except Exception:  # noqa: BLE001 - one harness's failure must not stop the pass
            logger.warning("harness auth pass failed for %s", harness, exc_info=True)
    return actions
