from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .config import ReviewDispatchConfig
from .no_op_checkpoint import _normalized_timestamps
from .restart_intensity import (  # noqa: F401  (deliberate re-export)
    _windowed_blocked_environment_at,
    _windowed_foreign_writer_reaps,
    _windowed_redispatch_at,
    _windowed_worker_death_at,
)
from . import host as _host
from .review_claim import ClaimPolicy, claimable

if TYPE_CHECKING:
    from .review_fleet_gate import FleetReviewCap


@dataclass(frozen=True)
class LocalReviewCapResult:
    clamped: bool
    max_local: int
    live_count: int
    available_slots: int
    dispatch_limit: int

    def report_fields(self) -> dict[str, int]:
        return {
            "max_local_review_processes": self.max_local,
            "live_review_count": self.live_count,
            "available_review_slots": self.available_slots,
        }


@dataclass(frozen=True)
class ReviewDispatchSelection:
    escalated_skipped: list[int]
    merge_conflict_routed: list[dict[str, Any]]
    dispatchable: list[dict[str, Any]]
    local_cap: LocalReviewCapResult
    dispatch_limit: int
    selected: list[dict[str, Any]]
    fleet_cap: FleetReviewCap | None = None
    fleet_clamped: bool = False

    def fleet_report_fields(self) -> dict[str, Any]:
        if self.fleet_cap is None:
            return {}
        return self.fleet_cap.report_fields(clamped=self.fleet_clamped)


def parse_issue_numbers(only_issues: str) -> list[int]:
    return [int(part) for part in only_issues.replace(" ", "").split(",") if part]


_MAX_RECOVERY_RETRY_PER_PASS = 1

_MAX_DEFERRED_CONCURRENCY_EXAMPLES = 5


def _is_recovery_candidate(
    issue: dict[str, Any],
    state: dict[str, Any],
    branch_name_for: Callable[[dict[str, Any]], str],
) -> bool:
    issue_number = int(issue["number"])
    prev_entry = state.get("issues", {}).get(str(issue_number), {})
    if prev_entry.get("status") != "dispatched":
        return False
    prev_branch = prev_entry.get("branch_name")
    return prev_branch == branch_name_for(issue)


def _select_dispatch_candidates(
    candidates: list[dict[str, Any]],
    dispatch_limit: int,
    state: dict[str, Any],
    branch_name_for: Callable[[dict[str, Any]], str],
    only_issues: str | None = None,
) -> tuple[list[dict[str, Any]], list[int], list[int], int]:
    if only_issues:
        wanted = parse_issue_numbers(only_issues)
        by_number = {int(issue["number"]): issue for issue in candidates}
        ordered = [by_number[number] for number in wanted if number in by_number]
        skipped_issue_numbers = sorted(set(wanted) - set(by_number))
    else:
        ordered = candidates
        skipped_issue_numbers = []

    recovery_flags = [_is_recovery_candidate(issue, state, branch_name_for) for issue in ordered]
    fresh_count = sum(1 for r in recovery_flags if not r)
    recovery_cap = min(
        _MAX_RECOVERY_RETRY_PER_PASS,
        max(0, dispatch_limit - fresh_count),
    )

    selected: list[dict[str, Any]] = []
    recovery_picked = 0
    if only_issues:
        for issue, is_recovery in zip(ordered, recovery_flags):
            if len(selected) >= dispatch_limit:
                break
            if is_recovery:
                if recovery_picked < recovery_cap:
                    selected.append(issue)
                    recovery_picked += 1
            else:
                selected.append(issue)
    else:
        fresh = [issue for issue, r in zip(ordered, recovery_flags) if not r]
        recovery = [issue for issue, r in zip(ordered, recovery_flags) if r]
        selected = fresh[:dispatch_limit] + recovery[:recovery_cap]

    selected_numbers = {int(issue["number"]) for issue in selected}
    deferred_by_concurrency = [
        int(issue["number"]) for issue in ordered if int(issue["number"]) not in selected_numbers
    ]
    deferred_by_concurrency_count = len(deferred_by_concurrency)

    return selected, skipped_issue_numbers, deferred_by_concurrency, deferred_by_concurrency_count


def _select_rework_candidates(
    candidates: list[dict[str, Any]],
    rework_limit: int,
    only_issues: str | None = None,
) -> tuple[list[dict[str, Any]], list[int], list[int], int]:
    if only_issues:
        wanted = parse_issue_numbers(only_issues)
        by_number = {int(issue["number"]): issue for issue in candidates}
        ordered = [by_number[number] for number in wanted if number in by_number]
    else:
        ordered = candidates
    selected = ordered[:rework_limit]
    selected_numbers = {int(issue["number"]) for issue in selected}
    deferred_by_concurrency_full = [
        int(issue["number"]) for issue in ordered if int(issue["number"]) not in selected_numbers
    ]
    deferred_by_concurrency_count = len(deferred_by_concurrency_full)
    deferred_by_concurrency = deferred_by_concurrency_full[:_MAX_DEFERRED_CONCURRENCY_EXAMPLES]
    return (
        selected,
        deferred_by_concurrency_full,
        deferred_by_concurrency,
        deferred_by_concurrency_count,
    )


def _reviewer_pid_alive(entry: dict[str, Any]) -> bool:
    from .live_session_count import REVIEW_LANE, _ghost_pid_alive

    return _ghost_pid_alive(entry, REVIEW_LANE)


def _apply_local_review_cap(
    dispatch_limit: int,
    max_local: int,
    live_count: int,
) -> LocalReviewCapResult:
    if max_local <= 0:
        return LocalReviewCapResult(
            clamped=False,
            max_local=0,
            live_count=live_count,
            available_slots=dispatch_limit,
            dispatch_limit=dispatch_limit,
        )

    available = max(0, max_local - live_count)
    clamped = available < dispatch_limit
    return LocalReviewCapResult(
        clamped=clamped,
        max_local=max_local,
        live_count=live_count,
        available_slots=available,
        dispatch_limit=min(dispatch_limit, available),
    )


def _credit_worker_death(
    entry: dict[str, Any],
    *,
    at: str | None = None,
    kind: str | None = None,
) -> list[str]:
    timestamp = at if at is not None else datetime.now(UTC).isoformat().replace("+00:00", "Z")
    kinds = entry.get("worker_death_failure_kinds")
    if not isinstance(kinds, dict):
        kinds = {}
    kinds[timestamp] = kind
    entry["worker_death_failure_kinds"] = kinds
    return _normalized_timestamps(entry.get("worker_death_at")) + [timestamp]


def _windowed_orphan_redispatch_at(
    entry: dict[str, Any],
    *,
    window_minutes: int,
) -> list[str]:
    raw = entry.get("orphan_redispatch_at")
    if not isinstance(raw, list):
        return []
    now = datetime.now(UTC)
    window_start = now - timedelta(minutes=window_minutes)
    result: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            continue
        try:
            if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start:
                result.append(t)
        except (ValueError, AttributeError):
            continue
    return result


def _is_review_dispatchable(
    state: dict[str, Any],
    pr_number: int,
    candidate: dict[str, Any],
    *,
    max_attempts: int = 3,
    now: datetime | None = None,
    max_consecutive_turn_limit_misses: int = 0,
) -> bool:
    pr_state = state["prs"].get(str(pr_number), {})
    return claimable(
        pr_state,
        ClaimPolicy(
            max_attempts=max_attempts,
            max_turn_limit_misses=max_consecutive_turn_limit_misses,
        ),
        now=now,
        is_alive=lambda: _reviewer_pid_alive(pr_state),
    )


def _select_review_dispatch_candidates(
    candidates: list[dict[str, Any]],
    state: dict[str, Any],
    review_dispatch_config: ReviewDispatchConfig,
    reviews_dir: Path,
    state_file: Path,
    resolved_now: datetime,
    limit: int | None,
    probe_mode: bool,
    fleet_cap: FleetReviewCap | None = None,
) -> ReviewDispatchSelection:
    max_attempts = review_dispatch_config.max_review_dispatch_attempts
    max_turn_limit_misses = review_dispatch_config.max_consecutive_turn_limit_misses
    escalated_skipped: list[int] = []
    merge_conflict_routed: list[dict[str, Any]] = []
    for c in candidates:
        pr_state = state.get("prs", {}).get(str(c["pr"]), {})
        issue_num_gate = pr_state.get("issue_number") or c.get("issue")
        issue_state_gate = (
            state.get("issues", {}).get(str(issue_num_gate), {})
            if issue_num_gate is not None
            else {}
        )
        if pr_state.get("status") == "escalated" or issue_state_gate.get("status") == "escalated":
            escalated_skipped.append(c["pr"])
            continue
        if (
            str(c.get("mergeable") or "").upper() == "CONFLICTING"
            or str(c.get("mergeStateStatus") or "").upper() == "DIRTY"
        ):
            if pr_state.get(
                "review_dispatch_status"
            ) == "review_dispatch_dispatched" and _reviewer_pid_alive(pr_state):
                continue
            merge_conflict_routed.append(c)
            continue
    escalated_skipped_set = set(escalated_skipped)
    merge_conflict_pr_set = {c["pr"] for c in merge_conflict_routed}
    dispatchable = [
        c
        for c in candidates
        if c["pr"] not in escalated_skipped_set
        and c["pr"] not in merge_conflict_pr_set
        and _is_review_dispatchable(
            state,
            c["pr"],
            c,
            max_attempts=max_attempts,
            now=resolved_now,
            max_consecutive_turn_limit_misses=max_turn_limit_misses,
        )
    ]
    max_local = review_dispatch_config.max_local_review_processes
    max_concurrent = review_dispatch_config.max_concurrent_reviews
    live_count = _host.current().sessions.live_reviews(reviews_dir, state_file)
    requested_limit = limit if limit is not None else len(dispatchable)
    local_cap = _apply_local_review_cap(requested_limit, max_local, live_count)
    if max_concurrent > 0:
        concurrent_available = max(0, max_concurrent - live_count)
        concurrent_cap = min(local_cap.dispatch_limit, concurrent_available)
    else:
        concurrent_cap = local_cap.dispatch_limit
    fleet_clamped = fleet_cap is not None and fleet_cap.available < concurrent_cap
    if fleet_cap is not None and fleet_clamped:
        concurrent_cap = fleet_cap.available
    dispatch_limit = 1 if probe_mode else concurrent_cap
    selected = dispatchable[:dispatch_limit]
    return ReviewDispatchSelection(
        escalated_skipped=escalated_skipped,
        merge_conflict_routed=merge_conflict_routed,
        dispatchable=dispatchable,
        local_cap=local_cap,
        dispatch_limit=dispatch_limit,
        selected=selected,
        fleet_cap=fleet_cap,
        fleet_clamped=fleet_clamped and not probe_mode,
    )
