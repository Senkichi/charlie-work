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
    Claimed,
    DeathCause,
    LaunchFailed,
    Launched,
    PacketBuilt,
    PolicyRequired,
    ReapView,
    ReviewerDied,
    VerdictMissed,
    VerdictRecorded,
    WentStale,
)
from charlie_work.state import (
    _REVIEW_DEAD_CLAIM_BACKSTOP_TIMEOUT_MINUTES,
    _REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
    is_claim_stale,
    without_review_dispatch_claim,
)

__all__ = ["cap_reached", "claimable", "reap_key", "reap_view", "step"]

# Issue #583: a Reviewer that exhausted its full turn budget did real
# PR-specific work, so a throttle tail on its final API call does not earn a
# refund; without the turn-limit guard the attempt cap never converges.
# Issue #1069: an unreadable or empty log is indeterminate, so the first
# bounded streak of deaths is refunded; once the streak passes the bound the
# condition is persistent and the attempt stays spent so the cap can converge.
# Issue #1808: a provider-side API error is an outage while its consecutive
# streak is within the bound; past the bound it stays counted so a persistent
# per-PR poison still converges. A zero API-error bound disables the rollback
# and treats the death as an ordinary verdictless death.
_REVIEWER_DIED_ROWS: Mapping[str, Mapping[str, Any]] = {
    "throttled_counted": {
        "counted": True,
        "reason": "provider_throttled_turn_limit_counted",
        "zero_streaks": ("review_log_unreadable_streak", "review_api_error_streak"),
        "streak_key": None,
    },
    "throttled_refund": {
        "counted": False,
        "reason": "provider_throttled",
        "zero_streaks": ("review_log_unreadable_streak", "review_api_error_streak"),
        "streak_key": None,
    },
    "unreadable_counted": {
        "counted": True,
        "reason": "review_log_persistently_unreadable",
        "zero_streaks": (),
        "streak_key": "review_log_unreadable_streak",
    },
    "unreadable_refund": {
        "counted": False,
        "reason": "review_log_unreadable",
        "zero_streaks": (),
        "streak_key": "review_log_unreadable_streak",
    },
    "api_error_counted": {
        "counted": True,
        "reason": "provider_api_error_counted",
        "zero_streaks": ("review_log_unreadable_streak",),
        "streak_key": "review_api_error_streak",
    },
    "api_error_refund": {
        "counted": False,
        "reason": "provider_api_error",
        "zero_streaks": ("review_log_unreadable_streak",),
        "streak_key": "review_api_error_streak",
    },
    "plain_counted": {
        "counted": True,
        "reason": None,
        "zero_streaks": ("review_log_unreadable_streak", "review_api_error_streak"),
        "streak_key": None,
    },
}

_WENT_STALE_NULL_KEYS: Mapping[str, tuple[str, ...]] = {
    "pending": (
        "review_dispatch_pending_at",
        "reviewer_pid",
        "reviewer_process_start_time",
    ),
    "dispatched": (
        "review_dispatched_at",
        "reviewer_pid",
        "reviewer_process_start_time",
    ),
    "unclaimed": (
        "review_dispatch_pending_at",
        "review_dispatched_at",
        "reviewer_pid",
        "reviewer_process_start_time",
    ),
}


def _refund_writes(record: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    n = int(record.get("review_dispatch_attempt_count", 0))
    fields = dict(without_review_dispatch_claim({}))
    if n > 0:
        fields["review_dispatch_attempt_count"] = n - 1
    return fields, n > 0


def _failed_writes(failed_at: str) -> dict[str, Any]:
    return {
        "review_dispatch_status": "review_dispatch_failed",
        "review_dispatch_failed_at": failed_at,
        "review_dispatch_pending_at": None,
        "review_dispatched_at": None,
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }


def _reviewer_died_outcome(
    record: Mapping[str, Any], s: ReviewerDied, policy: ClaimPolicy
) -> tuple[str, int | None]:
    if s.cause is DeathCause.THROTTLED:
        if record.get("review_turn_limit_summary_posted"):
            return "throttled_counted", None
        return "throttled_refund", None

    if s.cause is DeathCause.LOG_UNREADABLE:
        streak = int(record.get("review_log_unreadable_streak", 0)) + 1
        if policy.max_log_unreadable > 0 and streak > policy.max_log_unreadable:
            return "unreadable_counted", streak
        return "unreadable_refund", streak

    if s.cause is DeathCause.PROVIDER_API_ERROR and policy.max_api_errors > 0:
        streak = int(record.get("review_api_error_streak", 0)) + 1
        if streak > policy.max_api_errors:
            return "api_error_counted", streak
        return "api_error_refund", streak

    return "plain_counted", None


def _reviewer_died(record: Mapping[str, Any], s: ReviewerDied, policy: ClaimPolicy) -> ClaimChange:
    outcome, streak = _reviewer_died_outcome(record, s, policy)
    row = _REVIEWER_DIED_ROWS[outcome]
    counted = bool(row["counted"])
    if counted:
        fields = _failed_writes(s.failed_at)
        refunded = False
    else:
        fields, refunded = _refund_writes(record)
    for key in row["zero_streaks"]:
        fields[key] = 0
    streak_key = row["streak_key"]
    if streak_key is not None:
        fields[streak_key] = streak
    return ClaimChange(
        fields,
        counted=counted,
        refunded=refunded,
        reason=row["reason"],
        streak=streak,
    )


def _verdict_recorded() -> ClaimChange:
    # A recorded verdict completes the Review claim and proves the Reviewer
    # pipeline reached a conclusion: the in-flight Reviewer identity, the
    # dispatch-attempt count, and all three death streaks reset together. The
    # claim timestamps are deliberately left alone.
    return ClaimChange(
        {
            "review_dispatch_status": "review_dispatch_completed",
            "reviewer_pid": None,
            "reviewer_process_start_time": None,
            "review_dispatch_attempt_count": 0,
            "review_log_unreadable_streak": 0,
            "review_api_error_streak": 0,
            "review_turn_limit_miss_streak": 0,
        },
        counted=False,
        refunded=False,
        reason=None,
        streak=None,
    )


def _packet_built(record: Mapping[str, Any], s: PacketBuilt) -> ClaimChange:
    # Issue #1351: reset the dispatch attempt counter only when the packet is
    # for a genuinely new head. Rebuilding the packet for the same head (for
    # example a stale already_approved / head_matches=False loop that builds a
    # packet every pass) must not zero the counter: that reset races with the
    # dispatcher's claim-time increment and max_review_dispatch_attempts never
    # fires. ``review_dispatch_attempt_last_head`` baselines the head the count
    # is against, mirroring the no_op/conflict_rework_attempts_last_head
    # pattern; the counter resets only when the packetized head advances.
    # Issue #1439: the turn-limit miss streak follows the same same-head
    # preservation rule, or the cap-aware backstop never converges and a PR
    # that keeps hitting the turn limit on one head redispatches forever.
    fresh_dispatch_cycle = (
        record.get("review_dispatch_attempt_last_head") is None
        or record.get("review_dispatch_attempt_last_head") != s.head
    )
    return ClaimChange(
        {
            "review_dispatch_attempt_count": (
                0 if fresh_dispatch_cycle else int(record.get("review_dispatch_attempt_count", 0))
            ),
            "review_dispatch_attempt_last_head": s.head,
            # A new packet is a new review cycle, so prior unreadable-log and
            # API-error conditions do not count against it (issues #1069/#1808).
            "review_log_unreadable_streak": 0,
            "review_api_error_streak": 0,
            "review_turn_limit_miss_streak": (
                0 if fresh_dispatch_cycle else int(record.get("review_turn_limit_miss_streak", 0))
            ),
        },
        counted=False,
        refunded=False,
        reason=None,
        streak=None,
    )


def _verdict_missed(record: Mapping[str, Any], s: VerdictMissed) -> ClaimChange:
    # verdict_parsing reaches this package through review_harness_auth, so the
    # constants import stays inside the step to keep package initialization acyclic.
    from charlie_work.verdict_parsing import REVIEW_MISS_LAUNCH_FAILED, REVIEW_MISS_TURN_LIMIT

    # ``review_turn_limit_summary_posted`` means this dispatch lifecycle's
    # session did substantial work then died; a launch failure is environmental
    # and says nothing about the PR. Issue #1439: only a turn-limit death
    # increments the miss streak -- launch failures and mid-session deaths have
    # disjoint remediations and are not a "reviewer ran out of budget" signal.
    streak = int(record.get("review_turn_limit_miss_streak", 0))
    if s.reason == REVIEW_MISS_TURN_LIMIT:
        streak += 1
    return ClaimChange(
        {
            "review_miss_summary_posted": True,
            "review_turn_limit_summary_posted": s.reason != REVIEW_MISS_LAUNCH_FAILED,
            "review_turn_limit_miss_streak": streak,
        },
        counted=False,
        refunded=False,
        reason=None,
        streak=streak,
    )


def step(
    record: Mapping[str, Any], s: ClaimStep, policy: ClaimPolicy | None = None
) -> ClaimChange:
    """Decide the field writes for one Review claim step."""
    if isinstance(s, Claimed):
        fields: dict[str, Any] = {
            "review_dispatch_status": "review_dispatch_pending",
            "review_dispatch_pending_at": s.at,
            "review_dispatched_at": None,
            "review_dispatch_failed_at": None,
            "reviewer_pid": None,
            "reviewer_process_start_time": None,
            "review_dispatch_attempt_count": int(record.get("review_dispatch_attempt_count", 0))
            + 1,
            "review_turn_limit_summary_posted": False,
            "review_miss_summary_posted": False,
            "review_effort_arm": s.effort_arm,
            "review_effort_used": s.effort_used,
            "review_turn_cap": s.turn_cap,
        }
        if s.issue_number is not None:
            fields["issue_number"] = s.issue_number
        return ClaimChange(fields, counted=False, refunded=False, reason=None, streak=None)

    if isinstance(s, Launched):
        return ClaimChange(
            {
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": s.at,
                "review_dispatch_pending_at": None,
                "review_dispatch_failed_at": None,
                "review_dispatch_error": None,
                "reviewer_pid": s.pid,
                "reviewer_process_start_time": s.process_start_time,
            },
            counted=False,
            refunded=False,
            reason=None,
            streak=None,
        )

    if isinstance(s, LaunchFailed):
        return ClaimChange(
            {
                "review_dispatch_status": "review_dispatch_failed",
                "review_dispatch_failed_at": s.at,
                "review_dispatch_pending_at": None,
                "review_dispatched_at": None,
                "reviewer_pid": None,
                "reviewer_process_start_time": None,
                "review_dispatch_error": s.error,
            },
            counted=True,
            refunded=False,
            reason=None,
            streak=None,
        )

    if isinstance(s, ReviewerDied):
        if policy is None:
            raise PolicyRequired("ReviewerDied requires a ClaimPolicy")
        return _reviewer_died(record, s, policy)

    if isinstance(s, WentStale):
        fields = {
            "review_dispatch_status": "review_dispatch_failed",
            "review_dispatch_failed_at": s.failed_at,
        }
        fields.update(dict.fromkeys(_WENT_STALE_NULL_KEYS[s.stage], None))
        return ClaimChange(fields, counted=True, refunded=False, reason=None, streak=None)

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

    if isinstance(s, VerdictRecorded):
        return _verdict_recorded()

    if isinstance(s, PacketBuilt):
        return _packet_built(record, s)

    if isinstance(s, VerdictMissed):
        return _verdict_missed(record, s)

    fields, refunded = _refund_writes(record)
    return ClaimChange(fields, counted=False, refunded=refunded, reason=None, streak=None)


def reap_key(record: Mapping[str, Any], sidecar_started_at: str) -> str:
    """The issue #2110 compare-and-set key for one dead Reviewer session."""
    return (
        f"{record.get('review_dispatched_at')}|{sidecar_started_at}"
        f"|{record.get('review_exec_resume_count') or 0}"
    )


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
