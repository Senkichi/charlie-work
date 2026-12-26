from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping

from ..checks import CheckSummary

MERGEQUEUE_WEDGED_REVOKE = "mergequeue_wedged"

MERGEQUEUE_DWELL_FIELDS: tuple[str, ...] = (
    "mergequeue_since",
    "mergequeue_head_sha",
    "mergequeue_checked_at",
)


class FactNotGathered(ValueError): ...


class PlanKind(StrEnum):
    SKIP = "skip"
    NOT_FOUND = "not_found"
    REQUEST_REWORK = "request_rework"
    WAIT = "wait"
    HOLD = "hold"
    RERUN_OR_ESCALATE = "rerun_or_escalate"
    ESCALATE = "escalate"
    HAND_OFF = "hand_off"
    MERGE = "merge"
    NONE = "none"


class StageKind(StrEnum):
    PROCEED = "proceed"


class BranchStop(StrEnum):
    CONFLICT_IN_FLIGHT = "conflict_in_flight"
    CONFLICT_BLOCKED = "conflict_blocked"
    CONFLICT_CAP_EXCEEDED = "conflict_cap_exceeded"
    NOT_TRAIN_HEAD = "not_train_head"
    STALE_BASE = "stale_base"


class RevertStatus(StrEnum):
    CLEAN = "clean"
    DETECTED = "detected"
    UNDETERMINED = "undetermined"


class SyncOutcome(StrEnum):
    NOT_NEEDED = "not_needed"
    SKIPPED_QUEUED = "skipped_queued"
    NOT_ATTEMPTED = "not_attempted"
    FAILED = "failed"
    SAME_HEAD = "same_head"
    NEW_HEAD = "new_head"


class Hold(StrEnum):
    ESCALATED = "escalated"
    HUMAN_MERGE = "human_merge"
    HUMAN_MERGE_UNAVAILABLE = "human_merge_unavailable"
    MERGE_HOLD = "merge_hold"
    MERGE_HOLD_UNAVAILABLE = "merge_hold_unavailable"
    REVERT_UNDETERMINED = "revert_undetermined"
    CHECKS_UNAVAILABLE = "checks_unavailable"
    REQUEUE_CAPPED = "requeue_capped"
    HUMAN_BLOCK = "human_block"
    HUMAN_BLOCK_UNAVAILABLE = "human_block_unavailable"


@dataclass(frozen=True)
class Unavailable: ...


UNAVAILABLE = Unavailable()


@dataclass(frozen=True)
class VerdictFact:
    approved: bool
    reviewed_head_sha: str | None
    raw: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class PersistedPr:
    status: str | None = None
    mergequeue_revoked_reason: str | None = None
    failed_attempts: int = 0
    stale_base_deferrals: int = 0
    mergequeue_since: str | None = None
    mergequeue_head_sha: str | None = None
    mergequeue_checked_at: str | None = None
    mergequeue_requeues: int = 0
    mergequeue_requeues_head_sha: str | None = None
    conflict_cap_escalated: bool = False
    conflict_rework_attempts_escalated_head: str | None = None
    conflict_rework_attempts_last_head: str | None = None


@dataclass(frozen=True)
class MergePathConfig:
    auto_merge_enabled: bool = True
    mergequeue_label: str | None = None
    update_branch_strategy: str = "front_of_train"
    require_approved_review: bool = True
    failed_attempt_alarm: int = 3
    max_conflict_rework_attempts: int = 2
    human_merge_labels: tuple[str, ...] = ()
    review_dispatch_enabled: bool = True
    required_checks: tuple[str, ...] = ()
    readiness_no_ci_minutes: int = 15
    merge_strategy: str = "squash"
    skip_line_label: str | None = None
    priority_prefix: str = ""
    mergequeue_requeue_cap: int = 3
    honor_human_block: bool = False


@dataclass(frozen=True)
class AdmissionFacts:
    pr_number: int
    config: MergePathConfig
    persisted: PersistedPr | None
    pr_found: bool
    live_labels: frozenset[str]
    live_head_sha: str | None
    issue_number: int | None
    verdict: VerdictFact
    carry_forward: bool | None
    pr_escalated: bool = False
    issue_escalated: bool = False


@dataclass(frozen=True)
class Admission:
    kind: PlanKind | StageKind
    approved: bool = False
    mergequeue_label_reverted: bool = False
    self_revoked_stale_head: bool = False
    mergequeue_revoked_reason: str | None = None
    carry_forward_needed: bool = False
    head_moved: bool = False
    escalated: bool = False
    stamp_reviewing: bool = False
    transition_review_started: bool = False
    record_head_moved: bool = False


@dataclass(frozen=True)
class BranchFacts:
    pr_number: int
    config: MergePathConfig
    admission: Admission
    persisted: PersistedPr | None
    merge_conflict: bool
    issue_status: str | None
    train_head_param: int | None
    train_head: int | None | Unavailable = None
    base_currency_gated: bool | None = None
    base_current_read: bool = False
    base_current: bool | None = None
    should_update_branch: bool | None = None
    conflict_cap_stop: bool = False


@dataclass(frozen=True)
class BranchGate:
    kind: PlanKind | StageKind
    admission: Admission
    stop: BranchStop | None = None
    merge_conflict: bool = False
    sync_failed: bool = False
    request_sync: bool = False
    already_in_mergequeue: bool = False
    stale_base_reason: str | None = None


@dataclass(frozen=True)
class GateInputs:
    summary_ready: bool
    approved: bool
    require_approved_review: bool
    sync_failed: bool

    @property
    def can_merge(self) -> bool:
        return (
            self.summary_ready
            and (self.approved or not self.require_approved_review)
            and not self.sync_failed
        )

    def as_payload(self) -> dict[str, bool]:
        return {
            "summary_ready": self.summary_ready,
            "approved": self.approved,
            "require_approved_review": self.require_approved_review,
            "sync_failed": self.sync_failed,
        }


@dataclass(frozen=True)
class ReadinessFacts:
    pr_number: int
    config: MergePathConfig
    branch: BranchGate
    issue_number: int | None
    issue_status: str | None
    issue_reason_class: str | None
    revert: RevertStatus
    revert_reason: str | None
    checks: CheckSummary
    checks_unavailable: bool
    check_names_seen: frozenset[str]
    now: datetime
    pr_updated_at: str | None
    is_draft: bool
    human_merge_hold: bool
    human_merge_check_unavailable: bool
    pr_escalated: bool = False
    issue_escalated: bool = False
    containment_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class RevertVerdict:
    sync_failed: bool
    detected: bool
    undetermined: bool
    route: bool


@dataclass(frozen=True)
class Readiness:
    kind: PlanKind | StageKind
    gate: GateInputs
    branch: BranchGate
    issue_number: int | None
    summary: CheckSummary
    checks_unavailable: bool
    pending_only: bool
    cross_pr_revert_detected: bool = False
    cross_pr_revert_undetermined: bool = False
    cross_pr_revert_reason: str | None = None
    route_cross_pr_revert: bool = False
    readiness_stall: bool = False
    infra_eligible: bool = False
    deescalate: bool = False
    human_merge_hold: bool = False
    human_merge_check_unavailable: bool = False
    containment_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class HoldFacts:
    config: MergePathConfig
    persisted: PersistedPr | None
    issue_status: str | None
    pr_escalated: bool
    issue_escalated: bool
    should_merge: bool
    merge_hold: bool | None = None
    merge_hold_unavailable: bool = False
    human_block: bool | None = None
    human_block_unavailable: bool = False
    human_block_source: str | None = None
    live_head_sha: str | None = None


@dataclass(frozen=True)
class MergePlan:
    kind: PlanKind
    readiness: Readiness
    escalated_merge_hold: bool = False
    should_merge: bool = False
    action_merge: bool = False
    action_hand_off: bool = False
    action_human_merge: bool = False
    read_merge_hold: bool = False
    merge_hold: bool = False
    merge_hold_unavailable: bool = False
    read_human_block: bool = False
    human_block: bool = False
    human_block_unavailable: bool = False
    human_block_source: str | None = None
    reset_failed_attempts_on_hand_off: bool = False
    holds: frozenset[Hold] = frozenset()
    conflict_rework: bool = False
    check_failure_rework: bool = False
    mergequeue_requeues: int = 0
    mergequeue_requeue_capped: bool = False
    requeue_rework: bool = False


@dataclass(frozen=True)
class EffectResults:
    mergequeue_label_applied: bool | None = None
    merge_output: str | None = None
    merged_at: str | None = None
    branch_deleted: bool | None = None
    update_open_prs_results: tuple[Mapping[str, Any], ...] | None = None
    cancel_results: Mapping[str, Any] | None = None
    human_merge_label_error: Mapping[str, Any] | None = None
    cross_pr_revert_routed: bool = False
    conflict_routed: bool = False
    conflict_escalated: bool = False
    check_failure_routed: bool = False
    requeue_routed: bool = False
    requeue_escalated: bool = False
    rework_label_error: Mapping[str, Any] | None = None
    issue_status_after: str | None = None


@dataclass(frozen=True)
class AccountingFacts:
    pr_number: int
    issue_number: int | None
    config: MergePathConfig
    locked: PersistedPr
    deadline_spent: bool
    now_iso: str
    live_head_sha: str | None
    mergeable: str | None = None
    merge_state_status: str | None = None


@dataclass(frozen=True)
class EventSpec:
    kind: str
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class Accounting:
    handoff_failed: bool
    failed_attempts: int
    stale_base_deferrals: int
    alarm: bool
    warning: str | None
    merge_alert_ok: bool
    merged: bool
    pr_status: str | None
    mergequeue_since: str | None
    mergequeue_head_sha: str | None
    mergequeue_requeues: int | None = None
    mergequeue_requeues_head_sha: str | None = None
    events: tuple[EventSpec, ...] = ()
