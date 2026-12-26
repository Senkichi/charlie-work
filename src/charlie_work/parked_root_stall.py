"""Long-parked sink-root stall detection and cadence markers (issue #3838).

A dependency root parked in the human/operator sink can leave every ready
issue behind it undispatchable while the repo still has worker capacity. The
dispatch-staleness and operator-queue-impact signals already measure pieces
of that shape; this module turns the measured shape into one operator-facing
attention-digest entry without making notification failure part of the pass
result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .config import OrchestratorConfig
from .operator_queue_impact import (
    OperatorQueueImpact,
    operator_queue_impact_signature,
    should_fire_operator_queue_impact,
)
from .state import SINK_STATUSES

_MARKER_KEY = "parked_root_stall_signature"
_AGE_BUCKET_SENTINEL = "parked_root_stall"


@dataclass(frozen=True)
class ParkedRootStall:
    """One qualifying long-parked root and the impact it is responsible for."""

    issue_number: int
    pr_number: int | None
    parked_days: float
    blocked_ready_count: int
    blocked_ready_issue_numbers: tuple[int, ...]
    parking_reason_first_line: str
    sink_kind: str


@dataclass(frozen=True)
class ParkedRootStallPlan:
    """The notification decision for one observed pass."""

    stalls: tuple[ParkedRootStall, ...]
    signature: dict[str, Any] | None
    fire: bool
    clear_marker: bool
    zero_dispatchable: bool
    worker_slot_free: bool


def _section(data: dict[str, Any]) -> dict[str, Any]:
    section = data.get("deescalation_pass")
    return dict(section) if isinstance(section, dict) else {}


def parked_root_stall_baseline(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the durable cadence signature for the parked-root-stall alert."""
    baseline = _section(data).get(_MARKER_KEY)
    return dict(baseline) if isinstance(baseline, dict) else None


def record_parked_root_stall_signature(
    data: dict[str, Any],
    signature: dict[str, Any],
    *,
    alerted_at: str,
) -> dict[str, Any]:
    """Persist the alert signature after its digest reaches the sink."""
    section = _section(data)
    section[_MARKER_KEY] = {**signature, "alerted_at": alerted_at}
    return {**data, "deescalation_pass": section}


def clear_parked_root_stall_baseline(data: dict[str, Any]) -> dict[str, Any]:
    """Drop the cadence marker once no qualifying root remains."""
    section = _section(data)
    if _MARKER_KEY not in section:
        return data
    section.pop(_MARKER_KEY, None)
    return {**data, "deescalation_pass": section}


def _parse_terminal_since(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _parked_days(terminal_since: Any, now: datetime) -> float | None:
    parsed = _parse_terminal_since(terminal_since)
    if parsed is None:
        return None
    return round((now - parsed).total_seconds() / 86400.0, 2)


def _parked_pr_number(state: dict[str, Any], issue_number: int) -> int | None:
    parked_candidates: list[int] = []
    open_candidates: list[int] = []
    prs = state.get("prs", {})
    if not isinstance(prs, dict):
        return None
    for key, entry in prs.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("issue_number") != issue_number:
            continue
        try:
            number = int(entry.get("number") or key)
        except (TypeError, ValueError):
            continue
        status = entry.get("status")
        if status in SINK_STATUSES:
            parked_candidates.append(number)
        elif status not in ("closed", "merged"):
            open_candidates.append(number)
    if parked_candidates:
        return min(parked_candidates)
    return min(open_candidates) if open_candidates else None


def _first_line(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    lines = value.splitlines()
    return lines[0].strip() if lines else ""


def qualifying_parked_root_stalls(
    state: dict[str, Any],
    impact: OperatorQueueImpact,
    *,
    now: datetime,
    threshold_hours: float,
) -> tuple[ParkedRootStall, ...]:
    """Select sink roots old enough and blocking at least one ready issue.

    Unknown ``terminal_since`` is non-qualifying rather than zero-aged: the
    acceptance condition is that the root is *known* to have been parked past
    the threshold.
    """
    if threshold_hours <= 0 or not impact.observed:
        return ()
    impacts_by_root = {
        root_impact.root_issue_number: root_impact.blocked_ready_issue_numbers
        for root_impact in impact.root_impacts
    }
    issues = state.get("issues", {})
    if not isinstance(issues, dict):
        return ()
    stalls: list[ParkedRootStall] = []
    for root in impact.roots:
        blocked_ready = impacts_by_root.get(root, ())
        if not blocked_ready:
            continue
        issue_entry = issues.get(str(root))
        if not isinstance(issue_entry, dict):
            continue
        status = issue_entry.get("status")
        if status not in SINK_STATUSES:
            continue
        parked_days = _parked_days(issue_entry.get("terminal_since"), now)
        if parked_days is None or parked_days * 24.0 < threshold_hours:
            continue
        if status == "blocked":
            sink_kind = "reviewer_blocked"
        elif issue_entry.get("reason_class") == "mechanical":
            sink_kind = "operator_queue"
        else:
            sink_kind = "human_needed"
        stalls.append(
            ParkedRootStall(
                issue_number=root,
                pr_number=_parked_pr_number(state, root),
                parked_days=parked_days,
                blocked_ready_count=len(blocked_ready),
                blocked_ready_issue_numbers=blocked_ready,
                parking_reason_first_line=_first_line(issue_entry.get("escalation_reason")),
                sink_kind=sink_kind,
            )
        )
    return tuple(stalls)


def parked_root_stall_signature(
    stalls: tuple[ParkedRootStall, ...],
) -> dict[str, Any]:
    """Build the root-set signature in the operator-impact edge-detection shape.

    ``over_threshold`` and ``age_bucket`` are constant sentinels here so the
    shared edge detector reduces to the two dimensions this alert owns: root
    membership and the time since the last successful notification.
    """
    return operator_queue_impact_signature(
        root_issue_numbers=[stall.issue_number for stall in stalls],
        over_threshold=True,
        age_bucket=_AGE_BUCKET_SENTINEL,
    )


def should_fire_parked_root_stall(
    baseline: dict[str, Any] | None,
    current: dict[str, Any],
    *,
    now: datetime,
    reminder_hours: float,
) -> bool:
    """Reuse the operator-impact edge detector for this alert's cadence.

    ``reminder_hours == 0`` disables unchanged-set reminders while preserving
    first-observation and changed-root edges.
    """
    effective_reminder = reminder_hours if reminder_hours > 0 else float("inf")
    return should_fire_operator_queue_impact(
        baseline,
        current,
        now=now,
        qualifies=True,
        reminder_hours=effective_reminder,
    )


def pass_observed_zero_dispatchable(pass_data: dict[str, Any] | None) -> bool:
    """Whether this pass's dispatch lane observed zero dispatchable issues."""
    if not isinstance(pass_data, dict):
        return False
    dispatch = pass_data.get("dispatch")
    if not isinstance(dispatch, dict):
        return False
    reachability = dispatch.get("backlog_reachability")
    if not isinstance(reachability, dict):
        return False
    return reachability.get("observed") is True and reachability.get("dispatchable") == 0


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def pass_has_free_worker_slot(
    config: OrchestratorConfig,
    pass_data: dict[str, Any] | None,
) -> bool:
    """Whether the pass's concurrency reading leaves at least one worker slot.

    Missing readings are treated as not-free rather than as capacity: the
    alert's premise is a pass that positively observed both sides of the
    stall. With all concurrency caps at their zero/unlimited defaults, no
    reading is needed because capacity is unbounded by construction.
    """
    if not isinstance(pass_data, dict):
        return False

    repo_cap = config.dispatch.max_concurrent_sessions
    if repo_cap > 0:
        available = _int_or_none(pass_data.get("available_slots"))
        if available is not None:
            if available <= 0:
                return False
        else:
            live = _int_or_none(pass_data.get("live_session_count"))
            if live is None or repo_cap - live <= 0:
                return False

    fleet_cap = config.fleet.global_max_concurrent_sessions
    if fleet_cap > 0:
        fleet_live = _int_or_none(pass_data.get("fleet_live_session_count"))
        if fleet_live is None or fleet_cap - fleet_live <= 0:
            return False

    caps = pass_data.get("harness_concurrency_limits")
    if isinstance(caps, dict) and caps:
        live_counts = pass_data.get("harness_live_session_counts")
        if not isinstance(live_counts, dict):
            return False
        harness_has_room = False
        for entry in config.worker.chain:
            cap = _int_or_none(caps.get(entry.harness))
            if cap is None:
                harness_has_room = True
                break
            if cap == 0:
                continue
            live = _int_or_none(live_counts.get(entry.harness))
            if live is not None and live < cap:
                harness_has_room = True
                break
        if not harness_has_room:
            return False
    return True


def plan_parked_root_stall(
    state: dict[str, Any],
    impact: OperatorQueueImpact,
    config: OrchestratorConfig,
    pass_data: dict[str, Any] | None,
    *,
    now: datetime,
) -> ParkedRootStallPlan:
    """Decide whether this pass should emit the parked-root-stall digest."""
    threshold_hours = config.deescalation.parked_root_stall_threshold_hours
    stalls = qualifying_parked_root_stalls(
        state,
        impact,
        now=now,
        threshold_hours=threshold_hours,
    )
    if not stalls:
        return ParkedRootStallPlan((), None, False, True, False, False)

    signature = parked_root_stall_signature(stalls)
    zero_dispatchable = pass_observed_zero_dispatchable(pass_data)
    worker_slot_free = pass_has_free_worker_slot(config, pass_data)
    fire = False
    if zero_dispatchable and worker_slot_free:
        fire = should_fire_parked_root_stall(
            parked_root_stall_baseline(state),
            signature,
            now=now,
            reminder_hours=config.deescalation.parked_root_stall_reminder_hours,
        )
    return ParkedRootStallPlan(
        stalls,
        signature,
        fire,
        False,
        zero_dispatchable,
        worker_slot_free,
    )


def parked_root_stall_event_payload(
    stalls: tuple[ParkedRootStall, ...],
    *,
    zero_dispatchable: bool,
    worker_slot_free: bool,
) -> dict[str, Any]:
    """Audit payload for one emitted parked-root-stall alert."""
    return {
        "root_issue_numbers": [stall.issue_number for stall in stalls],
        "zero_dispatchable": zero_dispatchable,
        "worker_slot_free": worker_slot_free,
        "roots": [
            {
                "issue_number": stall.issue_number,
                "pr_number": stall.pr_number,
                "parked_days": stall.parked_days,
                "blocked_ready_count": stall.blocked_ready_count,
                "blocked_ready_issue_numbers": list(stall.blocked_ready_issue_numbers),
                "parking_reason_first_line": stall.parking_reason_first_line,
                "sink_kind": stall.sink_kind,
            }
            for stall in stalls
        ],
    }


def parked_root_stall_log_line(stalls: tuple[ParkedRootStall, ...]) -> str:
    """Human-readable digest content naming every qualifying root."""
    parts: list[str] = []
    for stall in stalls:
        pr_text = f"pr=#{stall.pr_number}" if stall.pr_number is not None else "pr=none"
        reason = stall.parking_reason_first_line or "none"
        parts.append(
            f"root=#{stall.issue_number} {pr_text} "
            f"parked_days={stall.parked_days:.2f} "
            f"blocked_ready={stall.blocked_ready_count} "
            f"sink={stall.sink_kind} reason={reason}"
        )
    return "; ".join(parts)
