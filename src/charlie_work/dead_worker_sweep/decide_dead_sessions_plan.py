from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from ..restart_intensity import escalation_class
from .decide_dead_sessions import (
    BACKGROUND_EXIT_FAILURE_KIND,
    dead_fallback_kind,
    launch_failure_escalates,
    launch_failure_redispatch_at,
    redispatch_verdict,
)

CROSS_REPO_HOP_KIND = "cross_repo_hop"
PROVIDER_SUSPENDED_KIND = "provider_suspended"
LAUNCH_FAILURE_PERSIST_SOURCE = "dead_sessions_launch_failure"
DEAD_REAP_PERSIST_SOURCE = "dead_sessions_reap"


@dataclass(frozen=True)
class PersistFailure:
    source: str


@dataclass(frozen=True)
class EscalateLaunchFailure: ...


@dataclass(frozen=True)
class ReapSidecar: ...


@dataclass(frozen=True)
class RestoreRework: ...


@dataclass(frozen=True)
class WarnLiteralTmp: ...


@dataclass(frozen=True)
class EmitBackgroundExit: ...


@dataclass(frozen=True)
class EmitProviderSuspended: ...


@dataclass(frozen=True)
class ReclaimOrRoute: ...


Step = (
    PersistFailure
    | EscalateLaunchFailure
    | ReapSidecar
    | RestoreRework
    | WarnLiteralTmp
    | EmitBackgroundExit
    | EmitProviderSuspended
    | ReclaimOrRoute
)


def plan_launch_failed(failure_kind: str | None, *, has_open_pr: bool) -> tuple[Step, ...]:
    steps: list[Step] = []
    if failure_kind:
        steps.append(PersistFailure(LAUNCH_FAILURE_PERSIST_SOURCE))
    if launch_failure_escalates(failure_kind, has_open_pr=has_open_pr):
        steps.append(EscalateLaunchFailure())
    steps.extend((ReapSidecar(), RestoreRework()))
    return tuple(steps)


@dataclass(frozen=True)
class DeadClassification:
    post_mortem_first: bool
    session_completed: bool
    fallback_kind: str | None


def plan_dead_classification(
    *, is_completed: bool, worktree_unknown: bool, background_exit: bool = False
) -> DeadClassification:
    return DeadClassification(
        post_mortem_first=not is_completed,
        session_completed=is_completed,
        fallback_kind=dead_fallback_kind(
            is_completed=is_completed,
            worktree_unknown=worktree_unknown,
            background_exit=background_exit,
        ),
    )


def plan_dead_reap(failure_kind: str | None) -> tuple[Step, ...]:
    steps: list[Step] = []
    if failure_kind:
        steps.append(PersistFailure(DEAD_REAP_PERSIST_SOURCE))
    steps.extend((ReapSidecar(), WarnLiteralTmp()))
    if failure_kind == BACKGROUND_EXIT_FAILURE_KIND:
        steps.append(EmitBackgroundExit())
    if failure_kind == PROVIDER_SUSPENDED_KIND:
        steps.append(EmitProviderSuspended())
    steps.append(ReclaimOrRoute())
    return tuple(steps)


class Reclaim(Enum):
    NO_OPEN_PR = "no_open_pr"
    OPEN_PR = "open_pr"


def reclaim_route(*, has_open_pr: bool) -> Reclaim:
    return Reclaim.OPEN_PR if has_open_pr else Reclaim.NO_OPEN_PR


class NoPrGate(Enum):
    SKIP = "skip"
    PARK = "park"
    PROCEED = "proceed"


def no_pr_gate(*, issue_found: bool, active_labels: Collection[str]) -> NoPrGate:
    if not issue_found:
        return NoPrGate.SKIP
    return NoPrGate.PROCEED if active_labels else NoPrGate.PARK


def wants_publish_salvage(*, ahead_count: int, has_repo_root: bool) -> bool:
    return ahead_count > 0 and has_repo_root


def wants_salvage_from_unsafe(*, ahead_count: int) -> bool:
    return ahead_count > 0


def scope_adjusted_kind(failure_kind: str | None, *, scope_passed: bool) -> str | None:
    return failure_kind if scope_passed else CROSS_REPO_HOP_KIND


@dataclass(frozen=True)
class LaunchEscalation:
    reason: str
    reason_class: str
    redispatch_at: tuple[str, ...]
    removed_labels: tuple[str, ...]


def plan_launch_escalation(
    windowed: Sequence[str],
    failure_kind: str,
    *,
    now: datetime,
    active_labels: Collection[str],
) -> LaunchEscalation:
    return LaunchEscalation(
        reason=failure_kind,
        reason_class=escalation_class(failure_kind).reason_class,
        redispatch_at=launch_failure_redispatch_at(windowed, now),
        removed_labels=tuple(sorted(active_labels)),
    )


@dataclass(frozen=True)
class ReclaimCommit:
    escalate: bool
    reason: str | None
    reason_class: str
    redispatch_at: tuple[str, ...]
    removed_labels: tuple[str, ...]
    add_ready: bool


def plan_reclaim_commit(
    windowed: Sequence[str],
    failure_kind: str | None,
    *,
    now: datetime,
    max_auto_redispatch: int,
    active_labels: Collection[str],
    ready_label_present: bool,
) -> ReclaimCommit:
    verdict = redispatch_verdict(
        windowed, failure_kind, now=now, max_auto_redispatch=max_auto_redispatch
    )
    return ReclaimCommit(
        escalate=verdict.escalate,
        reason=verdict.reason,
        reason_class=verdict.reason_class,
        redispatch_at=verdict.redispatch_at,
        removed_labels=tuple(sorted(active_labels)),
        add_ready=not ready_label_present,
    )


class OpenPrRoute(Enum):
    SKIP = "skip"
    RESTORE = "restore"
    INSPECT_PR = "inspect_pr"
    ROUTE_PRE_REVIEW = "route_pre_review"


def open_pr_route(*, is_completed: bool, has_rework_pr: bool) -> OpenPrRoute:
    if is_completed:
        return OpenPrRoute.SKIP
    return OpenPrRoute.INSPECT_PR if has_rework_pr else OpenPrRoute.RESTORE


def open_pr_candidate_route(*, is_candidate: bool) -> OpenPrRoute:
    return OpenPrRoute.ROUTE_PRE_REVIEW if is_candidate else OpenPrRoute.RESTORE
