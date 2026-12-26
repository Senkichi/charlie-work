from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..checks import CheckSummary
from ..dead_worker_sweep.effects_rework import _is_pr_updated_at_older_than
from .model import PersistedPr

if TYPE_CHECKING:
    from ..config import AutoMergeConfig

REWORK_ALREADY_ROUTED_STATUSES = (
    "escalated",
    "blocked",
    "dispatched",
    "dispatch_pending",
    "manifest_written",
    "rework_requested",
)

CONFLICT_REWORK_IN_FLIGHT_STATUSES = ("dispatched", "dispatch_pending", "manifest_written")

CONFLICT_ROUTE_EXCLUDED_STATUSES = ("manifest_written", "blocked")

CONFLICT_REWORK_CAP_EXCEEDED = "conflict_rework_attempts_cap_exceeded"


def conflict_cap_stop(persisted: PersistedPr | None, live_head_sha: str | None) -> bool:
    if persisted is None or not persisted.conflict_cap_escalated:
        return False
    anchor = (
        persisted.conflict_rework_attempts_escalated_head
        or persisted.conflict_rework_attempts_last_head
    )
    return bool(anchor) and bool(live_head_sha) and anchor == live_head_sha


CHECK_ROUTE_EXCLUDED_STATUSES = REWORK_ALREADY_ROUTED_STATUSES


def is_pending_only(summary: CheckSummary) -> bool:
    return (
        bool(summary.pending)
        and not summary.failed
        and not summary.missing
        and not summary.infra_failed
        and not summary.infra_blocked
        and not summary.unavailable
    )


def format_merge_attempt_alarm_message(
    pr_number: int,
    attempts: int,
    summary: CheckSummary,
    mergeable: str | None = None,
    merge_state_status: str | None = None,
) -> str:
    buckets: list[str] = []
    if summary.missing:
        buckets.append("required checks missing while GitHub shows the PR open")
    if summary.pending:
        buckets.append(f"pending: {', '.join(summary.pending)}")
    if summary.failed:
        buckets.append(f"failed: {', '.join(summary.failed)}")
    if summary.infra_failed:
        buckets.append(f"infra_failed: {', '.join(summary.infra_failed)}")
    if summary.infra_blocked:
        buckets.append(f"infra_blocked: {', '.join(summary.infra_blocked)}")
    if summary.unavailable:
        buckets.append(f"unavailable: {', '.join(summary.unavailable)}")
    if not buckets:
        norm_mergeable = str(mergeable or "").upper()
        norm_merge_state = str(merge_state_status or "").upper()
        known_mergeable = bool(norm_mergeable) and norm_mergeable != "UNKNOWN"
        known_merge_state = bool(norm_merge_state) and norm_merge_state != "UNKNOWN"
        if known_mergeable or known_merge_state:
            buckets.append(
                f"mergeable={norm_mergeable or 'UNKNOWN'}, "
                f"mergeStateStatus={norm_merge_state or 'UNKNOWN'}, "
                "all required checks passed"
            )
        else:
            buckets.append("check summary unknown")
    checks_str = "; ".join(buckets)
    pass_str = "pass" if attempts == 1 else "passes"
    return f"PR #{pr_number} approved but unmergeable for {attempts} {pass_str}: {checks_str}"


def readiness_no_ci_stall(
    *,
    check_names_seen: Collection[str],
    updated_at: str | None,
    now: datetime,
    required_checks: Collection[str],
    minutes: int,
) -> bool:
    if minutes <= 0 or not required_checks:
        return False
    if any(name in check_names_seen for name in required_checks):
        return False
    return _is_pr_updated_at_older_than({"updatedAt": updated_at}, now, minutes)


def is_readiness_no_ci_stall(
    pr: dict[str, Any],
    checks: list[dict[str, Any]],
    config: AutoMergeConfig,
    now: datetime,
) -> bool:
    return readiness_no_ci_stall(
        check_names_seen={str(check.get("name") or "") for check in checks},
        updated_at=pr.get("updatedAt"),
        now=now,
        required_checks=config.required_checks,
        minutes=config.readiness_no_ci_minutes,
    )
