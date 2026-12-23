from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .dead_dispatched_timer import LOCAL_PARK_DEFER_FIELDS
from .salvage_retry import RETRY_COUNT_FIELD

UNESCALATE_PR_RESET_FIELDS = (
    "review_dispatch_attempt_count",
    "review_dispatch_attempt_last_head",
    "review_log_unreadable_streak",
    "review_api_error_streak",
    "review_turn_limit_miss_streak",
    "request_changes_count",
    "conflict_rework_attempts",
    "conflict_rework_attempts_last_head",
    "conflict_rework_attempts_escalated_head",
    "conflict_rework_attempts_stall_since",
    "conflict_rework_attempts_stall_head",
    "consecutive_mergequeue_requeues",
    "mergequeue_requeues_head_sha",
    "mergequeue_rework_attempts",
    "mergequeue_rework_attempts_last_head",
    "mergequeue_rework_attempts_escalated_head",
    "mergequeue_rework_attempts_stall_since",
    "mergequeue_rework_attempts_stall_head",
    "local_merge_conflict_rework_attempts",
    "local_suite_failed_rework_attempts",
    "local_suite_infra_relaunch_count",
    "local_suite_resync_count",
    "local_suite_orphan_count",
    "local_merge_rework_reason",
    "local_gate_abort_streak",
    "local_gate_abort_streak_patch_id",
    "no_op_rework_attempts",
    "no_op_rework_attempts_last_head",
    "no_op_rework_attempts_escalated_head",
    "no_op_rework_attempts_stall_since",
    "no_op_rework_attempts_stall_head",
    "closing_keyword_autofix_attempts",
    "review_dispatch_status",
    "review_dispatch_failed_at",
    "review_dispatch_pending_at",
    "review_dispatched_at",
    "reviewer_pid",
    "reviewer_process_start_time",
    "review_turn_limit_summary_posted",
    "review_miss_summary_posted",
    "janitor_ok",
    "janitor_failures",
    "janitor_warnings",
    "ci_run_never_created_head",
    "workflow_no_jobs_head",
    "ci_absence_probed_attempts",
    "escalation_reason",
    "escalation_reasons_seen",
    "label_error",
    "cross_family_regen",
    "rescue_attempted",
    "rescue_cause",
    "rescue_dispatched_at",
    "foreign_issue_ref",
)
UNESCALATE_ISSUE_RESET_FIELDS = (
    "dispatch_failed_at",
    "redispatch_at",
    "worker_death_at",
    "orphan_redispatch_head_sha",
    "orphan_redispatch_at",
    "orphan_redispatch_counted_dispatch",
    "dead_worker_failure_kind",
    "dead_worker_failure_classified_at",
    "throttle_reap_rearm_count",
    *LOCAL_PARK_DEFER_FIELDS,
    "live_handoff_routed_outcome_at",
    "escalation_reason",
    "escalation_reasons_seen",
    "reason_class",
    "auto_deescalation_count",
    "deescalation_cap_notified_at",
    "rework_budget_reset_for_terminal_since",
    "label_error",
    "worker_pid",
    "worker_process_start_time",
    "dispatched_at",
    "blocked_environment_at",
    "escalation_deferred_live_worker",
    RETRY_COUNT_FIELD,
)

UNESCALATE_CLEARED_REASON_KEY = "unescalate_cleared_reason"
UNESCALATE_CLEARED_AT_KEY = "unescalate_cleared_at"

UNESCALATE_VERDICT_VOIDED_AT_KEY = "unescalate_verdict_voided_at"

UNESCALATE_RELEASED_HEAD_KEY = "unescalate_released_head"


def stamp_unescalate_cleared_markers(
    updated: dict[str, Any], entry: Mapping[str, Any], *, now: str
) -> dict[str, Any]:
    updated.pop(UNESCALATE_CLEARED_REASON_KEY, None)
    updated.pop(UNESCALATE_CLEARED_AT_KEY, None)
    cleared_reason = entry.get("escalation_reason")
    if isinstance(cleared_reason, str) and cleared_reason:
        updated[UNESCALATE_CLEARED_REASON_KEY] = cleared_reason
        updated[UNESCALATE_CLEARED_AT_KEY] = now
    return updated


def stamp_unescalate_released_head(
    updated: dict[str, Any], released_head: str | None
) -> dict[str, Any]:
    updated.pop(UNESCALATE_RELEASED_HEAD_KEY, None)
    if released_head:
        updated[UNESCALATE_RELEASED_HEAD_KEY] = released_head
    return updated


REWORK_BUDGET_RESET_BY_ESCALATION_REASON: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "max_rework_cycles_exceeded": (("request_changes_count",), ()),
    "no_op_rework_attempts_cap_exceeded": (
        ("no_op_rework_attempts",),
        (
            "no_op_rework_attempts_last_head",
            "no_op_rework_attempts_escalated_head",
            "no_op_rework_attempts_stall_since",
            "no_op_rework_attempts_stall_head",
        ),
    ),
    "no_op_rework_attempts_stall_exceeded": (
        ("no_op_rework_attempts",),
        (
            "no_op_rework_attempts_last_head",
            "no_op_rework_attempts_escalated_head",
            "no_op_rework_attempts_stall_since",
            "no_op_rework_attempts_stall_head",
        ),
    ),
    "conflict_rework_attempts_cap_exceeded": (
        ("conflict_rework_attempts",),
        (
            "conflict_rework_attempts_last_head",
            "conflict_rework_attempts_escalated_head",
            "conflict_rework_attempts_stall_since",
            "conflict_rework_attempts_stall_head",
        ),
    ),
    "conflict_rework_attempts_stall_exceeded": (
        ("conflict_rework_attempts",),
        (
            "conflict_rework_attempts_last_head",
            "conflict_rework_attempts_escalated_head",
            "conflict_rework_attempts_stall_since",
            "conflict_rework_attempts_stall_head",
        ),
    ),
    "mergequeue_rework_attempts_cap_exceeded": (
        ("mergequeue_rework_attempts", "consecutive_mergequeue_requeues"),
        (
            "mergequeue_requeues_head_sha",
            "mergequeue_rework_attempts_last_head",
            "mergequeue_rework_attempts_escalated_head",
            "mergequeue_rework_attempts_stall_since",
            "mergequeue_rework_attempts_stall_head",
        ),
    ),
    "mergequeue_rework_attempts_stall_exceeded": (
        ("mergequeue_rework_attempts", "consecutive_mergequeue_requeues"),
        (
            "mergequeue_requeues_head_sha",
            "mergequeue_rework_attempts_last_head",
            "mergequeue_rework_attempts_escalated_head",
            "mergequeue_rework_attempts_stall_since",
            "mergequeue_rework_attempts_stall_head",
        ),
    ),
    "pr_body_closing_keyword_autofix_failed": (("closing_keyword_autofix_attempts",), ()),
    "local_merge_rework_cap_exceeded": (
        (
            "local_merge_conflict_rework_attempts",
            "local_suite_failed_rework_attempts",
        ),
        ("local_merge_rework_reason",),
    ),
    "local_merge_gate_infra_exhausted": (("local_suite_infra_relaunch_count",), ()),
    "local_gate_abort_streak_exceeded": (
        ("local_gate_abort_streak",),
        ("local_gate_abort_streak_patch_id",),
    ),
    "max_review_dispatch_attempts_exceeded": (
        ("review_dispatch_attempt_count",),
        ("review_dispatch_attempt_last_head",),
    ),
    "max_consecutive_turn_limit_misses_exceeded": (
        ("review_turn_limit_miss_streak", "review_dispatch_attempt_count"),
        ("review_dispatch_attempt_last_head",),
    ),
}

ISSUE_BUDGET_RESET_BY_ESCALATION_REASON: dict[str, tuple[str, ...]] = {
    "redispatch_cap_exceeded": ("redispatch_at",),
    "worker_death_loop": ("worker_death_at", "redispatch_at"),
    "dispatch_blocked_environment": ("blocked_environment_at",),
    "dispatch_failed_cap_exceeded": ("dispatch_failed_at",),
}
