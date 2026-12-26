from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .write_gate import WriteGate

from .adapter_fate_profile import AdapterFateProfile, classify_for, profile_for  # noqa: F401
from .failure_classifier import classify_failure  # noqa: F401
from . import host as _host
from .state import parse_iso_timestamp as _state_parse_iso_timestamp
from .state import (
    record_dead_worker_failure_kind,
    set_throttled_until,
)
from .throttle_signatures import (
    is_provider_throttle_failure,
)
from .worker import WorkerHealth
from .worker_fate_stale import (  # noqa: F401
    collect_fate,
    report_stale_evidence,
    stale_evidence_events,
    stale_evidence_key,
    stale_terminal_fate,
)

_EMPTY_RAW: Mapping[str, Any] = MappingProxyType({})


class EvidenceSource(StrEnum):
    TERMINAL = "terminal"
    WORKTREE = "worktree"


class StaleReason(StrEnum):
    OLDER_THAN_DISPATCH = "older_than_dispatch"
    HEAD_MISMATCH = "head_mismatch"


@dataclass(frozen=True)
class OutcomeEvidence:
    source: EvidenceSource
    written_at: datetime | None
    outcome: str | None
    push_succeeded: bool | None
    pr_created: bool | None
    head_sha: str | None
    raw: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_RAW)

    def __post_init__(self) -> None:
        if not isinstance(self.raw, MappingProxyType):
            object.__setattr__(self, "raw", MappingProxyType(dict(self.raw)))


@dataclass(frozen=True)
class TerminalEvidence:
    ended_at: datetime
    exit_code: int | None
    outcome: OutcomeEvidence | None = None


@dataclass(frozen=True)
class BranchEvidence:
    remote_head_sha: str | None
    remote_ahead: int | None
    unpushed: int | None
    open_pr_number: int | None
    pr_known: bool
    local_ahead: int | None = None


@dataclass(frozen=True)
class FailureEvidence:
    kind: str | None
    throttled_until: datetime | None
    fresh: bool
    role_key: tuple[str | None, str | None] = (None, None)

    @classmethod
    def from_classification(
        cls,
        kind: str | None,
        throttled_until_iso: str | None,
        *,
        fresh: bool,
        role_key: tuple[str | None, str | None] = (None, None),
    ) -> FailureEvidence:
        return cls(
            kind=kind,
            throttled_until=_state_parse_iso_timestamp(throttled_until_iso),
            fresh=fresh,
            role_key=role_key,
        )


@dataclass(frozen=True)
class FateEvidence:
    issue_number: int
    adapter: str
    dispatched_at: datetime | None
    pid_alive: bool
    health: WorkerHealth | None
    terminal: TerminalEvidence | None
    worktree_outcome: OutcomeEvidence | None
    branch: BranchEvidence
    failure: FailureEvidence | None = None


@dataclass(frozen=True)
class StaleEvidence:
    source: EvidenceSource
    reason: StaleReason
    written_at: datetime | None
    evidence_head: str | None
    live_head: str | None


@dataclass(frozen=True)
class FateBasis:
    issue_number: int
    pid_alive: bool
    outcome: OutcomeEvidence | None
    exit_code: int | None
    stale: tuple[StaleEvidence, ...]
    rule: str
    dispatched_at: datetime | None = None


@dataclass(frozen=True)
class Live:
    basis: FateBasis
    health: WorkerHealth | None


@dataclass(frozen=True)
class Completed:
    basis: FateBasis
    pr_number: int
    head_sha: str | None


@dataclass(frozen=True)
class PushedWithoutPr:
    basis: FateBasis
    head_sha: str | None


@dataclass(frozen=True)
class Stranded:
    basis: FateBasis
    unpushed: int
    failure: FailureEvidence | None


@dataclass(frozen=True)
class Blocked:
    basis: FateBasis
    reason: str | None


@dataclass(frozen=True)
class Throttled:
    basis: FateBasis
    failure: FailureEvidence


@dataclass(frozen=True)
class Crashed:
    basis: FateBasis
    failure: FailureEvidence | None


WorkerFate = Live | Completed | PushedWithoutPr | Stranded | Blocked | Throttled | Crashed


def is_alive(pid: int | None, process_start_time: float | None) -> bool:
    return _host.current().probe.is_alive(pid, process_start_time)


def _rule_suffix(dispatched_at: datetime | None) -> str:
    return "-nodispatch" if dispatched_at is None else ""


def _dispatch_fresh(written_at: datetime | None, dispatched_at: datetime | None) -> bool:
    if dispatched_at is None:
        return True
    return written_at is not None and written_at > dispatched_at


def _head_fresh(evidence_head: str | None, live_head: str | None) -> bool:
    if evidence_head is None or live_head is None:
        return True
    return evidence_head == live_head


def _carries_no_claim(candidate: OutcomeEvidence) -> bool:
    return (
        candidate.outcome is None
        and candidate.push_succeeded is None
        and candidate.pr_created is None
        and candidate.head_sha is None
    )


def _evaluate_candidate(
    candidate: OutcomeEvidence | None,
    *,
    dispatched_at: datetime | None,
    live_head: str | None,
) -> tuple[bool, StaleEvidence | None]:
    if candidate is None or _carries_no_claim(candidate):
        return False, None
    dispatch_ok = _dispatch_fresh(candidate.written_at, dispatched_at)
    head_ok = _head_fresh(candidate.head_sha, live_head)
    if dispatch_ok and head_ok:
        return True, None
    reason = StaleReason.HEAD_MISMATCH if not head_ok else StaleReason.OLDER_THAN_DISPATCH
    stale = StaleEvidence(
        source=candidate.source,
        reason=reason,
        written_at=candidate.written_at,
        evidence_head=candidate.head_sha,
        live_head=live_head,
    )
    return False, stale


@dataclass(frozen=True)
class _FreshOutcome:
    outcome: OutcomeEvidence | None
    outcome_suffix: str
    exit_code: int | None
    stale: tuple[StaleEvidence, ...]


def _resolve_freshness(evidence: FateEvidence) -> _FreshOutcome:
    live_head = evidence.branch.remote_head_sha
    stale: list[StaleEvidence] = []

    terminal_outcome = evidence.terminal.outcome if evidence.terminal else None
    terminal_fresh, terminal_stale = _evaluate_candidate(
        terminal_outcome, dispatched_at=evidence.dispatched_at, live_head=live_head
    )
    if terminal_stale is not None:
        stale.append(terminal_stale)

    worktree_fresh, worktree_stale = _evaluate_candidate(
        evidence.worktree_outcome, dispatched_at=evidence.dispatched_at, live_head=live_head
    )
    if worktree_stale is not None:
        stale.append(worktree_stale)

    if terminal_fresh:
        chosen = terminal_outcome
        suffix = _rule_suffix(evidence.dispatched_at)
    elif worktree_fresh:
        chosen = evidence.worktree_outcome
        suffix = _rule_suffix(evidence.dispatched_at)
    else:
        chosen = None
        suffix = ""

    exit_code: int | None = None
    if evidence.terminal is not None:
        if _dispatch_fresh(evidence.terminal.ended_at, evidence.dispatched_at):
            exit_code = evidence.terminal.exit_code
        else:
            stale.append(
                StaleEvidence(
                    source=EvidenceSource.TERMINAL,
                    reason=StaleReason.OLDER_THAN_DISPATCH,
                    written_at=evidence.terminal.ended_at,
                    evidence_head=None,
                    live_head=live_head,
                )
            )

    return _FreshOutcome(
        outcome=chosen, outcome_suffix=suffix, exit_code=exit_code, stale=tuple(stale)
    )


def _is_pushed(outcome: OutcomeEvidence, branch: BranchEvidence) -> bool:
    if branch.remote_head_sha is not None and outcome.head_sha is not None:
        return branch.remote_head_sha == outcome.head_sha
    return branch.remote_ahead is not None and branch.remote_ahead > 0


def _completed_or_pushed(
    basis: FateBasis, branch: BranchEvidence, *, head_sha: str | None
) -> Completed | PushedWithoutPr:
    if branch.open_pr_number is not None:
        return Completed(basis=basis, pr_number=branch.open_pr_number, head_sha=head_sha)
    return PushedWithoutPr(basis=basis, head_sha=head_sha)


def resolve_fate(evidence: FateEvidence, *, now: datetime) -> WorkerFate:  # noqa: ARG001
    fresh = _resolve_freshness(evidence)
    outcome = fresh.outcome
    branch = evidence.branch

    def basis(rule: str, *, outcome_used: OutcomeEvidence | None = outcome) -> FateBasis:
        return FateBasis(
            issue_number=evidence.issue_number,
            pid_alive=evidence.pid_alive,
            outcome=outcome_used,
            exit_code=fresh.exit_code,
            stale=fresh.stale,
            rule=rule,
            dispatched_at=evidence.dispatched_at,
        )

    if outcome is not None and outcome.outcome == "blocked":
        reason = outcome.raw.get("reason") if isinstance(outcome.raw, Mapping) else None
        return Blocked(basis=basis(f"R2{fresh.outcome_suffix}"), reason=reason)

    if outcome is not None and outcome.push_succeeded is True:
        pushed = _is_pushed(outcome, branch)
        head_sha = outcome.head_sha or branch.remote_head_sha
        if pushed:
            if branch.open_pr_number is not None:
                return Completed(
                    basis=basis(f"R4+R5+R8{fresh.outcome_suffix}"),
                    pr_number=branch.open_pr_number,
                    head_sha=head_sha,
                )
            if branch.pr_known:
                return PushedWithoutPr(
                    basis=basis(f"R8{fresh.outcome_suffix} (pr_created claim ignored)"),
                    head_sha=head_sha,
                )
        elif branch.unpushed is not None and branch.unpushed > 0:
            return Stranded(
                basis=basis(f"R3+R9{fresh.outcome_suffix}"),
                unpushed=branch.unpushed,
                failure=evidence.failure,
            )

    if evidence.pid_alive:
        return Live(basis=basis("R5"), health=evidence.health)

    if branch.unpushed is not None and branch.unpushed > 0:
        return Stranded(
            basis=basis("R3+R9"),
            unpushed=branch.unpushed,
            failure=evidence.failure,
        )

    if (
        branch.unpushed is None
        and branch.remote_ahead is None
        and branch.remote_head_sha is None
        and branch.local_ahead is not None
        and branch.local_ahead > 0
    ):
        return Stranded(
            basis=basis("R3+R9-remote-unknown"),
            unpushed=branch.local_ahead,
            failure=evidence.failure,
        )

    if (
        outcome is None
        and evidence.failure is not None
        and is_provider_throttle_failure(evidence.failure.kind)
    ):
        return Throttled(basis=basis("R6"), failure=evidence.failure)

    outcome_has_no_push_opinion = outcome is None or outcome.push_succeeded is not True

    if (
        outcome_has_no_push_opinion
        and fresh.exit_code == 0
        and (
            (branch.remote_ahead is not None and branch.remote_ahead > 0)
            or branch.open_pr_number is not None
        )
    ):
        return _completed_or_pushed(basis("R4"), branch, head_sha=branch.remote_head_sha)

    if outcome_has_no_push_opinion and branch.remote_ahead is not None and branch.remote_ahead > 0:
        return _completed_or_pushed(basis("R3"), branch, head_sha=branch.remote_head_sha)

    return Crashed(basis=basis("R10"), failure=evidence.failure)


parse_iso_timestamp = _state_parse_iso_timestamp


def fresh_terminal_record(
    record: Mapping[str, Any] | None,
    dispatched_at: datetime | None,
    *,
    issue_number: int | None = None,
    on_fate: Callable[[WorkerFate], None] | None = None,
) -> Mapping[str, Any] | None:
    if not isinstance(record, Mapping):
        return None
    ended_at = parse_iso_timestamp(record.get("ended_at"))
    if _dispatch_fresh(ended_at, dispatched_at):
        return record
    if on_fate is not None and issue_number is not None:
        on_fate(stale_terminal_fate(issue_number, ended_at, dispatched_at))
    return None


def _format_utc_z(moment: datetime) -> str:
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return aware.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def persist_failure(
    state: dict[str, Any],
    issue_number: int,
    failure: FailureEvidence,
    *,
    adapter_kind: str | None,
    now: datetime,
    source: str,
    write_gate: WriteGate | None = None,
) -> dict[str, Any]:
    new_state = state
    if failure.throttled_until is not None:
        new_state = set_throttled_until(
            new_state,
            _format_utc_z(failure.throttled_until),
            source=source,
            reason=failure.kind,
            adapter_kind=adapter_kind,
            harness=failure.role_key[0],
            model=failure.role_key[1],
            write_gate=write_gate,
        )
    if failure.kind is not None:
        new_state = record_dead_worker_failure_kind(
            new_state,
            issue_number,
            failure.kind,
            classified_at=_format_utc_z(now),
        )
    return new_state


@dataclass(frozen=True)
class PersistedFailure:
    kind: str | None
    is_throttle: bool
    classified_at: datetime | None = None

    def as_evidence(self) -> FailureEvidence | None:
        if self.kind is None:
            return None
        return FailureEvidence(kind=self.kind, throttled_until=None, fresh=False)


def persisted_failure(entry: Mapping[str, Any]) -> PersistedFailure:
    if not isinstance(entry, Mapping):
        return PersistedFailure(kind=None, is_throttle=False)
    kind = entry.get("dead_worker_failure_kind")
    return PersistedFailure(
        kind=kind,
        is_throttle=is_provider_throttle_failure(kind),
        classified_at=parse_iso_timestamp(entry.get("dead_worker_failure_classified_at")),
    )


def throttle_failure(fate: WorkerFate | None) -> FailureEvidence | None:
    if isinstance(fate, Throttled | Stranded | Crashed):
        failure = fate.failure
        if failure is not None and is_provider_throttle_failure(failure.kind):
            return failure
    return None
