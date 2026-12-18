"""Pure decisions for the Local merge gate."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from charlie_work.local_gate.model import (
    DEFAULT_BOUNDS,
    AbortStreak,
    GateBounds,
    GateClaim,
    GateCounters,
    RelaunchReason,
)


class NotGathered:
    """Sentinel type for a fact the gather step did not need to read."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "NOT_GATHERED"


NOT_GATHERED = NotGathered()


class FactNotGathered(ValueError):
    """A decision row needed a fact the gather step left unread."""


@dataclass(frozen=True)
class SuiteResultFact:
    payload: Mapping[str, Any]

    @property
    def ok(self) -> bool:
        return bool(self.payload.get("ok"))


@dataclass(frozen=True)
class RunnerFileFact:
    pid: int | None
    head_sha: str | None
    process_start_time: float | None
    started_at: str | None
    alive: bool | NotGathered


@dataclass(frozen=True)
class ClaimedFacts:
    pr_number: int
    claim: GateClaim
    counters: GateCounters
    live_head: str
    result: SuiteResultFact | None | NotGathered
    alive: bool | None | NotGathered
    age_seconds: float | None | NotGathered
    timeout_seconds: int | None | NotGathered
    runner_file: RunnerFileFact | None | NotGathered
    result_reread: SuiteResultFact | None | NotGathered


class StepKind(StrEnum):
    WAIT = "wait"
    HEAL = "heal"
    END = "end"


class ClaimEnd(StrEnum):
    TIMED_OUT = "timed_out"
    ORPHANED = "orphaned"


@dataclass(frozen=True)
class GateStep:
    kind: StepKind
    end: ClaimEnd | None
    pid: int | None
    heal: Mapping[str, Any] | None
    counters: GateCounters | None
    escalate: bool
    detail: str | None


def needs_liveness(facts: ClaimedFacts) -> bool:
    """The claimed pid is probed only when no result settled the claim first."""
    return facts.result is None and facts.claim.pid is not None


def needs_runner_file(facts: ClaimedFacts) -> bool:
    """The runner pid file is read only for a claim that is not live."""
    return facts.result is None and facts.alive is not True


def needs_reread(facts: ClaimedFacts) -> bool:
    """The result is reread only when no live runner-file claim can heal the record."""
    if facts.result is not None:
        return False
    runner_file = facts.runner_file
    if runner_file is None or runner_file is NOT_GATHERED:
        return True
    return (
        runner_file.pid is None
        or runner_file.head_sha != facts.claim.head
        or runner_file.alive is False
    )


def heal_updates(runner_file: RunnerFileFact, claim: GateClaim) -> dict[str, Any]:
    """The three record keys rewritten when the runner file carries the live pid."""
    return {
        "local_suite_pid": runner_file.pid,
        "local_suite_process_start_time": runner_file.process_start_time,
        "local_suite_started_at": runner_file.started_at or claim.started_at,
    }


def _wait_step(pid: int | None) -> GateStep:
    return GateStep(
        kind=StepKind.WAIT,
        end=None,
        pid=pid,
        heal=None,
        counters=None,
        escalate=False,
        detail=None,
    )


def _end_step(
    end: ClaimEnd,
    *,
    pid: int | None = None,
    counters: GateCounters | None = None,
    escalate: bool = False,
    detail: str | None = None,
) -> GateStep:
    return GateStep(
        kind=StepKind.END,
        end=end,
        pid=pid,
        heal=None,
        counters=counters,
        escalate=escalate,
        detail=detail,
    )


def decide_claim(facts: ClaimedFacts, bounds: GateBounds = DEFAULT_BOUNDS) -> GateStep:
    """Decide the no-result rows of one claimed gate poll.

    A result row needs facts this decision does not have; when either result
    read holds a payload, that missing fact is reported rather than silently
    treating the claim as unresolved.
    """
    if isinstance(facts.result, SuiteResultFact) or isinstance(
        facts.result_reread, SuiteResultFact
    ):
        raise FactNotGathered("base_sha_now")
    if facts.result is NOT_GATHERED:
        raise FactNotGathered("result")

    pid = facts.claim.pid
    if pid is not None:
        if facts.alive is NOT_GATHERED:
            raise FactNotGathered("alive")
        if facts.alive:
            if facts.age_seconds is NOT_GATHERED:
                raise FactNotGathered("age_seconds")
            if facts.timeout_seconds is NOT_GATHERED:
                raise FactNotGathered("timeout_seconds")
            if facts.age_seconds > facts.timeout_seconds:
                return _end_step(ClaimEnd.TIMED_OUT, pid=pid)
            return _wait_step(pid)

    runner_file = facts.runner_file
    if runner_file is NOT_GATHERED:
        raise FactNotGathered("runner_file")
    if (
        runner_file is not None
        and runner_file.pid is not None
        and runner_file.head_sha == facts.claim.head
    ):
        if runner_file.alive is NOT_GATHERED:
            raise FactNotGathered("runner_file.alive")
        if runner_file.alive:
            return GateStep(
                kind=StepKind.HEAL,
                end=None,
                pid=runner_file.pid,
                heal=heal_updates(runner_file, facts.claim),
                counters=None,
                escalate=False,
                detail=None,
            )

    if facts.result_reread is NOT_GATHERED:
        raise FactNotGathered("result_reread")
    # Dead pid + no usable result: the wrapper exited without reporting --
    # never green. Relaunch bounded, then escalate the infrastructure anomaly.
    counters = facts.counters.bumped(RelaunchReason.ORPHAN)
    escalate = counters.orphan > bounds.max_orphans
    detail = None
    if escalate:
        detail = (
            "merge-gate suite runner died without writing a result "
            f"{counters.orphan - 1} times for pr-{facts.pr_number}"
        )
    return _end_step(
        ClaimEnd.ORPHANED,
        counters=counters,
        escalate=escalate,
        detail=detail,
    )


@dataclass(frozen=True)
class AbortStep:
    streak: AbortStreak
    escalate: bool
    detail: str | None


def decide_left_approved(
    streak: AbortStreak,
    reviewed_patch_id: str | None,
    bounds: GateBounds = DEFAULT_BOUNDS,
) -> AbortStep:
    """Decide the next "record left approved" abort streak and escalation."""
    count = streak.count
    if count and streak.patch_id != reviewed_patch_id:
        count = 0
    count += 1
    new_streak = AbortStreak(count=count, patch_id=reviewed_patch_id)
    escalate = count >= bounds.abort_streak_limit
    detail = None
    if escalate:
        detail = (
            f"local merge gate aborted {count} consecutive "
            "in-flight suites while the record's approved "
            "patch-id never changed (record keeps leaving "
            "'approved' after the gate claims it -- the "
            "zero-net-diff livelock shape, issue #2739)"
        )
    return AbortStep(streak=new_streak, escalate=escalate, detail=detail)
