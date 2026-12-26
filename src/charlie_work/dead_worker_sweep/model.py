from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from ..config import OrchestratorConfig

Phase = Literal["pre", "lock", "post"]


@dataclass(frozen=True)
class RepoFacts:
    has_repo_root: bool
    has_worktrees: bool
    repo_root_is_path: bool


@dataclass(frozen=True)
class SweepFacts:
    phase: Phase
    now: datetime
    stamp: str
    config: OrchestratorConfig
    snapshot: Mapping[str, Any]
    locked: Mapping[str, Any] | None
    pid_alive: Mapping[int, bool]
    repo: RepoFacts
    review_available: bool


@dataclass(frozen=True)
class ReadClock: ...


@dataclass(frozen=True)
class CollectLiveHandoff: ...


@dataclass(frozen=True)
class FetchOpenPrs: ...


@dataclass(frozen=True)
class FetchOpenIssues:
    lane: Literal["no_pr", "unreviewed", "live_handoff"] = "no_pr"


@dataclass(frozen=True)
class ResolveFate:
    issue: int
    stage: Literal["no_pr", "pushed"]
    remote_head_sha: str | None = None
    ahead_count: int | None = None


@dataclass(frozen=True)
class StripAndFlag:
    issue: int
    kind: Literal["worker_declared_blocked", "zero_artifact", "cross_repo_scope"]


@dataclass(frozen=True)
class CloseVerifiedNoChanges:
    issue: int
    detail: str


@dataclass(frozen=True)
class ProbeZeroArtifact:
    issue: int


@dataclass(frozen=True)
class ProbeCrossRepoScope:
    issue: int


@dataclass(frozen=True)
class ParkOrReclaim:
    issue: int


@dataclass(frozen=True)
class ParkBackstop:
    orphans: tuple[int, ...]
    escalated: tuple[int, ...]


@dataclass(frozen=True)
class SalvagePush:
    issue: int
    branch: str


@dataclass(frozen=True)
class ProbeRemoteBranch:
    issue: int
    branch: str


@dataclass(frozen=True)
class ProbeWorktreeHead:
    issue: int
    branch: str


@dataclass(frozen=True)
class ReadReviewDecision:
    pr_number: int
    head_sha: str | None
    stage: str = ""


@dataclass(frozen=True)
class FetchPrView:
    pr_number: int


@dataclass(frozen=True)
class OpenPrForBranch:
    issue: int
    branch: str
    source: Literal["pushed_orphan", "live_handoff"]


@dataclass(frozen=True)
class AdvanceToPrOpen:
    issue: int


@dataclass(frozen=True)
class CreditDeadWorker:
    issue: int
    classify_log: bool = True
    dispatched_at: str | None = None
    pr_number: int | None = None


@dataclass(frozen=True)
class ExemptThrottleCleanExit:
    issue: int
    dispatched_at: str | None = None
    pr_number: int | None = None


@dataclass(frozen=True)
class ReadTerminal:
    issue: int


@dataclass(frozen=True)
class ReadCompletedOutcome:
    issue: int
    pr_number: int
    live_head_sha: str
    branch: str


@dataclass(frozen=True)
class ReadBlockedOutcome:
    issue: int


@dataclass(frozen=True)
class ApplyOutcomes:
    routes: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class ReadAppliedHeads:
    issue: int


@dataclass(frozen=True)
class Review:
    issue: int
    pr_number: int
    reason: str


@dataclass(frozen=True)
class GuardedUpdate:
    issue: int
    set_items: tuple[tuple[str, Any], ...]
    stamp_fields: tuple[str, ...] = ()
    require_status: str | None = None
    require_pr_reviewed_head: str | None = None
    event: tuple[str, tuple[tuple[str, Any], ...]] | None = None


@dataclass(frozen=True)
class DrainNoOp:
    routes: tuple[Any, ...]


Request = (
    ReadClock
    | CollectLiveHandoff
    | FetchOpenPrs
    | FetchOpenIssues
    | ResolveFate
    | StripAndFlag
    | CloseVerifiedNoChanges
    | ProbeZeroArtifact
    | ProbeCrossRepoScope
    | ParkOrReclaim
    | ParkBackstop
    | SalvagePush
    | ProbeRemoteBranch
    | ProbeWorktreeHead
    | ReadReviewDecision
    | FetchPrView
    | OpenPrForBranch
    | AdvanceToPrOpen
    | CreditDeadWorker
    | ExemptThrottleCleanExit
    | ReadTerminal
    | ReadCompletedOutcome
    | ReadBlockedOutcome
    | ApplyOutcomes
    | ReadAppliedHeads
    | Review
    | GuardedUpdate
    | DrainNoOp
)
REQUEST_TYPES = tuple(Request.__args__)

LOCK_LEGAL = (
    OpenPrForBranch,
    AdvanceToPrOpen,
    CreditDeadWorker,
    ExemptThrottleCleanExit,
    ReadTerminal,
    ReadCompletedOutcome,
    ReadBlockedOutcome,
    ReadReviewDecision,
)
POST_LEGAL = (ApplyOutcomes, ReadAppliedHeads, Review, GuardedUpdate, DrainNoOp)


@dataclass(frozen=True)
class LiveHandoffFound:
    candidates: Mapping[int, Mapping[str, Any]]


@dataclass(frozen=True)
class IssuesResult:
    issues_by_number: Mapping[int, Mapping[str, Any]]


@dataclass(frozen=True)
class FateResult:
    branch: str
    kind: str
    blocked_escalatable: bool
    blocked_reason_kind: str = ""
    blocked_detail: str = ""
    throttled: bool = False
    verified_no_changes: bool = False
    pushed_without_pr: bool = False
    worker_outcome: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class LabelWrite:
    ok: bool
    removed_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifiedCloseResult:
    ok: bool
    removed_labels: tuple[str, ...] = ()
    reason: str | None = None


@dataclass(frozen=True)
class ScopeResult:
    passed: bool
    reason: str | None = None


@dataclass(frozen=True)
class BackstopResult:
    deferred: Mapping[int, str]
    reclaim_results: Mapping[int, Mapping[str, Any]]


@dataclass(frozen=True)
class SalvagePushResult:
    pushed: bool
    old_remote_sha: str | None = None
    new_remote_sha: str | None = None
    commit_count: int | None = None
    skip_reason: str | None = None
    error: str | None = None
    push_transient: bool | None = None


@dataclass(frozen=True)
class RemoteProbe:
    ahead_count: int | None
    ahead_error: str | None
    head_sha: str | None
    head_probe_failed: bool = False


@dataclass(frozen=True)
class ReviewDecisionFacts:
    decision: str | None
    stale: bool
    missing: bool
    reviewed_head_sha: str | None


@dataclass(frozen=True)
class PrOpenResult:
    pr_number: int | None
    error: str | None


@dataclass(frozen=True)
class CreditResult:
    failure_kind: str | None
    throttled_until: str | None


@dataclass(frozen=True)
class TerminalFacts:
    exit_code: Any
    duration_seconds: Any


@dataclass(frozen=True)
class ReviewResult:
    ok: bool
    routed_to_rework: bool
    closed_unmerged_converged: bool
    escalation_deferred_live_worker: bool
    is_no_op_rework: bool
    raised_error: str | None
    entry_status: str | None
    pr_reviewed_head_sha: str | None
    entry_branch: str | None


@dataclass(frozen=True)
class Emit:
    kind: str
    payload: Mapping[str, Any]
    level: str | None = None
    audit_only: bool = False


@dataclass(frozen=True)
class UpdateIssue:
    issue: int
    set_fields: Mapping[str, Any] = field(default_factory=dict)
    clear_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class Escalate:
    issue: int
    reason: str
    reason_class: str
    pr_number: int | None = None
    issue_extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReportStaleEvidence:
    bucket: Literal["live_handoff", "no_pr", "swept"]


@dataclass(frozen=True)
class RoutePreReviewRework:
    issue: int
    pr_number: int
    reason: str


@dataclass(frozen=True)
class TransitionLabel:
    issue: int
    edge: Literal["escalated", "rework_requested"]
    persist_label_error: bool = False


Commit = (
    Emit | UpdateIssue | Escalate | ReportStaleEvidence | RoutePreReviewRework | TransitionLabel
)
COMMIT_TYPES = tuple(Commit.__args__)


@dataclass(frozen=True)
class SweepPlan:
    requests: tuple[Request, ...]
    commits: tuple[Commit, ...]


@dataclass(frozen=True)
class NoOpRoute:
    issue_number: int
    pr_number: int
    live_head_sha: str | None
    reason: str
    branch: str | None


@dataclass(frozen=True)
class ReviewRoute:
    issue_number: int
    pr_number: int
    reviewed_head_sha: str | None
    live_head_sha: str | None
    fingerprint: str
    reason: str
    awaits_applied_head: bool = False


@dataclass(frozen=True)
class PreOutcome:
    orphans: tuple[int, ...]
    no_pr_orphans: tuple[int, ...]
    pr_by_issue: Mapping[int, Mapping[str, Any]]
    details: Mapping[int, Mapping[str, Any]]
    candidates: Mapping[int, Mapping[str, Any]]
    escalations: Mapping[int, tuple[str, Mapping[str, Any]]]
    deferred: Mapping[int, str]
    reclaim_results: Mapping[int, Mapping[str, Any]]
    unreviewed: Mapping[int, tuple[str, ...]]
    live_candidates: Mapping[int, Mapping[str, Any]]
    pr_already_open: Mapping[int, Mapping[str, Any]]
    salvage_events: tuple[tuple[str, Mapping[str, Any]], ...]
    heads: Mapping[int, str | None]
    early_exit: bool
    now: datetime


@dataclass(frozen=True)
class LockOutcome:
    outcome_apply_routes: tuple[tuple[int, int], ...]
    review_routes: tuple[ReviewRoute, ...]
    no_op_routes: tuple[NoOpRoute, ...]
    reap_escalations: tuple[int, ...]
