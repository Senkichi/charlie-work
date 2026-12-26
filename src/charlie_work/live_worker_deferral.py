from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .state import load_state, state_lock, utc_now
from .write_gate import WriteGate, require_write_gate

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .worker import IssueWorkerLiveness


def _live_worker_cap_escalation_deferrals(
    lanes: Iterable[tuple[Iterable[int], str]],
    *,
    issues: Mapping[str, Any],
    sessions_dir: Path,
    config: OrchestratorConfig,
    now: datetime,
) -> dict[int, tuple[str, IssueWorkerLiveness]]:
    from .worker import issue_worker_liveness

    deferrals: dict[int, tuple[str, IssueWorkerLiveness]] = {}
    for lane, reason in lanes:
        for issue_number in lane:
            if issue_number in deferrals:
                continue
            entry = issues.get(str(issue_number), {})
            verdict = issue_worker_liveness(
                issue_number,
                entry if isinstance(entry, dict) else {},
                sessions_dir,
                config,
                now,
            )
            if verdict.live:
                deferrals[issue_number] = (reason, verdict)
    return deferrals


def _filter_cap_escalation_lanes_for_live_workers(
    lanes: Iterable[tuple[Iterable[int], str]],
    *,
    issues: Mapping[str, Any],
    sessions_dir: Path,
    config: OrchestratorConfig,
    now: datetime,
) -> tuple[list[list[int]], dict[int, tuple[str, IssueWorkerLiveness]]]:
    lane_lists = [(list(lane), reason) for lane, reason in lanes]
    deferrals = _live_worker_cap_escalation_deferrals(
        lane_lists,
        issues=issues,
        sessions_dir=sessions_dir,
        config=config,
        now=now,
    )
    filtered = [
        [number for number in lane if number not in deferrals] for lane, _reason in lane_lists
    ]
    return filtered, deferrals


def _defer_cap_escalation_for_live_worker(
    state: dict[str, Any],
    issue_number: int,
    *,
    verdict: IssueWorkerLiveness,
    reason: str,
    write_gate: WriteGate,
) -> dict[str, Any]:
    write_gate = require_write_gate(write_gate)
    state.setdefault("issues", {})
    issue_key = str(issue_number)
    prior = state["issues"].get(issue_key)
    entry = dict(prior) if isinstance(prior, dict) else {}
    marker = entry.get("escalation_deferred_live_worker")
    same_worker = (
        isinstance(marker, dict)
        and marker.get("worker_source") == verdict.source
        and marker.get("worker_pid") == verdict.pid
        and marker.get("session_started_at") == verdict.session_started_at
    )
    if same_worker:
        return state
    entry["number"] = issue_number
    entry["escalation_deferred_live_worker"] = {
        "worker_source": verdict.source,
        "worker_pid": verdict.pid,
        "session_started_at": verdict.session_started_at,
        "deferred_at": utc_now(),
        "reason": reason,
    }
    state["issues"][issue_key] = entry
    return write_gate.record_event(
        state,
        "escalation_deferred_live_worker",
        {
            "issue_number": issue_number,
            "reason": reason,
            "worker_source": verdict.source,
            "worker_pid": verdict.pid,
            "session_started_at": verdict.session_started_at,
            "last_activity_at": verdict.last_activity_at,
            "last_activity_source": verdict.last_activity_source,
            "liveness_reason": verdict.reason,
        },
    )


def _record_cap_escalation_deferrals(
    deferrals: Mapping[int, tuple[str, IssueWorkerLiveness]],
    *,
    write_gate: WriteGate,
) -> None:
    write_gate = require_write_gate(write_gate)
    if not deferrals:
        return
    with state_lock(write_gate.state_path):
        state = load_state(write_gate.state_path)
        for issue_number in sorted(deferrals):
            reason, verdict = deferrals[issue_number]
            state = _defer_cap_escalation_for_live_worker(
                state,
                issue_number,
                verdict=verdict,
                reason=reason,
                write_gate=write_gate,
            )
        write_gate.save_state(state)


def _defer_janitor_cap_escalation_for_live_worker(
    issue_number: int,
    issue_state: Mapping[str, Any],
    *,
    attempts_key: str,
    attempts: int,
    max_attempts: int,
    sessions_dir: Path,
    config: OrchestratorConfig,
    write_gate: WriteGate,
    now: datetime,
) -> IssueWorkerLiveness | None:
    write_gate = require_write_gate(write_gate)
    if not (max_attempts > 0 and attempts > max_attempts):
        return None
    deferrals = _live_worker_cap_escalation_deferrals(
        (([issue_number], f"{attempts_key}_cap_exceeded"),),
        issues={str(issue_number): issue_state},
        sessions_dir=sessions_dir,
        config=config,
        now=now,
    )
    if issue_number not in deferrals:
        return None
    _record_cap_escalation_deferrals(deferrals, write_gate=write_gate)
    return deferrals[issue_number][1]
