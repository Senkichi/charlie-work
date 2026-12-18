"""Pure Review claim decisions.

``step`` maps one claim step to the exact field writes it implies, and the
predicates map one record projection to a claimability, reapability, or cap
answer. They perform no I/O and read no clock; callers supply both the record
projection and any timestamps inside the step value.
"""

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from charlie_work.review_claim.model import (
    CapExhausted,
    ClaimChange,
    ClaimPolicy,
    ClaimStep,
    ReapView,
)
from charlie_work.state import (
    _REVIEW_DEAD_CLAIM_BACKSTOP_TIMEOUT_MINUTES,
    _REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
    is_claim_stale,
    without_review_dispatch_claim,
)

__all__ = ["cap_reached", "claimable", "reap_view", "step"]


def step(
    record: Mapping[str, Any], s: ClaimStep, policy: ClaimPolicy | None = None
) -> ClaimChange:
    """Decide the field writes for one Review claim step."""
    if isinstance(s, CapExhausted):
        return ClaimChange(
            {
                "review_dispatch_status": "review_dispatch_failed",
                "review_dispatch_failed_at": s.at,
                "review_dispatch_pending_at": None,
                "review_dispatched_at": None,
                "reviewer_pid": None,
                "reviewer_process_start_time": None,
            },
            counted=True,
            refunded=False,
            reason=None,
            streak=None,
        )
    n = int(record.get("review_dispatch_attempt_count", 0))
    fields = dict(without_review_dispatch_claim({}))
    if n > 0:
        fields["review_dispatch_attempt_count"] = n - 1
    return ClaimChange(fields, counted=False, refunded=n > 0, reason=None, streak=None)


def claimable(
    record: Mapping[str, Any],
    policy: ClaimPolicy,
    *,
    now: datetime | None,
    is_alive: Callable[[], bool],
) -> bool:
    """Whether a new Reviewer may be claimed for this PR head now."""
    attempt_count = int(record.get("review_dispatch_attempt_count", 0))
    if attempt_count >= policy.max_attempts:
        return False

    if policy.max_turn_limit_misses > 0:
        miss_streak = int(record.get("review_turn_limit_miss_streak", 0))
        if miss_streak >= policy.max_turn_limit_misses:
            return False

    status = record.get("review_dispatch_status")
    if status is None or status == "review_dispatch_completed":
        return True

    if status == "review_dispatch_pending":
        pending_at = record.get("review_dispatch_pending_at")
        return pending_at is None or is_claim_stale(
            pending_at,
            timeout_minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
            now=now,
        )

    if status == "review_dispatch_dispatched":
        if is_alive():
            return False
        dispatched_at = record.get("review_dispatched_at")
        return dispatched_at is None or is_claim_stale(
            dispatched_at,
            timeout_minutes=_REVIEW_DEAD_CLAIM_BACKSTOP_TIMEOUT_MINUTES,
            now=now,
        )

    if status == "review_dispatch_failed":
        failed_at = record.get("review_dispatch_failed_at")
        return failed_at is None or is_claim_stale(
            failed_at,
            timeout_minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
            now=now,
        )

    return True


def reap_view(
    record: Mapping[str, Any],
    *,
    now: datetime | None,
    is_alive: Callable[[], bool],
    sidecar_fresh: bool = False,
) -> ReapView | None:
    """What the claim-level reap would do to this record, if it is open."""
    status = record.get("review_dispatch_status")
    if status == "review_dispatch_pending":
        claim_at = record.get("review_dispatch_pending_at")
        stale = is_claim_stale(
            claim_at,
            timeout_minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
            now=now,
        )
        return ReapView(stage="pending", claim_at=claim_at, stale=stale, would_reap=stale)

    if status != "review_dispatch_dispatched":
        return None

    claim_at = record.get("review_dispatched_at")
    stale = is_claim_stale(
        claim_at,
        timeout_minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
        now=now,
    )
    alive = is_alive()
    return ReapView(
        stage="dispatched",
        claim_at=claim_at,
        stale=stale,
        would_reap=stale and not alive and not sidecar_fresh,
    )


def cap_reached(record: Mapping[str, Any], policy: ClaimPolicy) -> str | None:
    """Which Review claim cap Escalation reason applies, if any."""
    if 0 < policy.max_turn_limit_misses <= int(record.get("review_turn_limit_miss_streak", 0)):
        return "max_consecutive_turn_limit_misses_exceeded"
    if int(record.get("review_dispatch_attempt_count", 0)) >= policy.max_attempts:
        return "max_review_dispatch_attempts_exceeded"
    return None
