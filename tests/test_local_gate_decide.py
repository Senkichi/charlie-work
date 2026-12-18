"""Pure decisions for the local merge gate."""

from __future__ import annotations

import dataclasses

import pytest

from charlie_work.local_gate.decide import (
    NOT_GATHERED,
    AbortStep,
    ClaimEnd,
    ClaimedFacts,
    FactNotGathered,
    GateStep,
    NotGathered,
    RunnerFileFact,
    StepKind,
    SuiteResultFact,
    decide_claim,
    decide_left_approved,
    heal_updates,
)
from charlie_work.local_gate.model import (
    DEFAULT_BOUNDS,
    AbortStreak,
    GateBounds,
    GateClaim,
    GateCounters,
)

LIMIT = DEFAULT_BOUNDS.abort_streak_limit


@pytest.mark.parametrize(
    (
        "stored_count",
        "stored_patch_id",
        "reviewed_patch_id",
        "expected_count",
        "expected_patch_id",
        "expected_escalate",
    ),
    [
        (0, None, "p", 1, "p", False),
        (1, "p", "p", 2, "p", False),
        (LIMIT - 1, "p", "p", LIMIT, "p", True),
        (LIMIT, "p", "p", LIMIT + 1, "p", True),
        (LIMIT - 1, "p", "q", 1, "q", False),
        (0, "p", "q", 1, "q", False),
        (LIMIT - 1, None, None, LIMIT, None, True),
    ],
    ids=[
        "first-abort",
        "same-patch-continues",
        "at-limit-escalates",
        "past-limit-stays-escalated",
        "changed-patch-rebaselines",
        "zero-count-does-not-rebaseline",
        "none-patch-id-matches-none",
    ],
)
def test_decide_left_approved(
    stored_count: int,
    stored_patch_id: str | None,
    reviewed_patch_id: str | None,
    expected_count: int,
    expected_patch_id: str | None,
    expected_escalate: bool,
) -> None:
    step = decide_left_approved(
        AbortStreak(count=stored_count, patch_id=stored_patch_id), reviewed_patch_id
    )

    assert step.streak == AbortStreak(count=expected_count, patch_id=expected_patch_id)
    assert step.escalate is expected_escalate


def test_decide_left_approved_detail_text() -> None:
    below = decide_left_approved(AbortStreak(), "p")
    at_limit = decide_left_approved(AbortStreak(count=LIMIT - 1, patch_id="p"), "p")

    assert below.detail is None
    assert at_limit.detail is not None
    assert f"aborted {LIMIT} consecutive" in at_limit.detail
    assert "consecutive in-flight suites" in at_limit.detail


def test_decide_left_approved_honours_custom_bounds() -> None:
    step = decide_left_approved(AbortStreak(), "p", bounds=GateBounds(abort_streak_limit=1))

    assert step.streak == AbortStreak(count=1, patch_id="p")
    assert step.escalate is True
    assert step.detail is not None


def test_abort_step_is_frozen() -> None:
    step = decide_left_approved(AbortStreak(), "p")

    assert isinstance(step, AbortStep)
    with pytest.raises(dataclasses.FrozenInstanceError):
        step.escalate = True  # type: ignore[misc]


def _claim(pid: int | None = 4243, *, head: str = "head") -> GateClaim:
    return GateClaim(
        pid=pid,
        process_start_time=10.0,
        started_at="started-at",
        log="suite.log",
        gate_dir="gate-dir",
        head=head,
        base_sha="base",
        argv=("python", "-m", "pytest"),
    )


def _claimed_facts(
    *,
    claim: GateClaim | None = None,
    counters: GateCounters | None = None,
    result: SuiteResultFact | None | NotGathered = None,
    alive: bool | NotGathered = NOT_GATHERED,
    age_seconds: float | NotGathered = NOT_GATHERED,
    timeout_seconds: int | NotGathered = NOT_GATHERED,
    runner_file: RunnerFileFact | None | NotGathered = NOT_GATHERED,
    result_reread: SuiteResultFact | None | NotGathered = NOT_GATHERED,
) -> ClaimedFacts:
    return ClaimedFacts(
        pr_number=7,
        claim=claim if claim is not None else _claim(),
        counters=counters if counters is not None else GateCounters(),
        live_head="head",
        result=result,
        alive=alive,
        age_seconds=age_seconds,
        timeout_seconds=timeout_seconds,
        runner_file=runner_file,
        result_reread=result_reread,
    )


def _orphan_step(counters: GateCounters, *, escalate: bool = False) -> GateStep:
    detail = None
    if escalate:
        detail = (
            "merge-gate suite runner died without writing a result "
            f"{counters.orphan - 1} times for pr-7"
        )
    return GateStep(
        kind=StepKind.END,
        end=ClaimEnd.ORPHANED,
        pid=None,
        heal=None,
        counters=counters,
        escalate=escalate,
        detail=detail,
    )


_WAIT_FACTS = _claimed_facts(alive=True, age_seconds=10.0, timeout_seconds=100)
_TIMEOUT_FACTS = _claimed_facts(alive=True, age_seconds=101.0, timeout_seconds=100)
_EQUAL_TIMEOUT_FACTS = _claimed_facts(alive=True, age_seconds=100.0, timeout_seconds=100)
_LIVE_RUNNER_FILE = RunnerFileFact(
    pid=4242,
    head_sha="head",
    process_start_time=11.0,
    started_at="runner-started-at",
    alive=True,
)
_DEAD_RUNNER_FILE = dataclasses.replace(_LIVE_RUNNER_FILE, alive=False)
_WRONG_HEAD_RUNNER_FILE = dataclasses.replace(_LIVE_RUNNER_FILE, head_sha="other-head")


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (
            _WAIT_FACTS,
            GateStep(
                kind=StepKind.WAIT,
                end=None,
                pid=4243,
                heal=None,
                counters=None,
                escalate=False,
                detail=None,
            ),
        ),
        (
            _TIMEOUT_FACTS,
            GateStep(
                kind=StepKind.END,
                end=ClaimEnd.TIMED_OUT,
                pid=4243,
                heal=None,
                counters=None,
                escalate=False,
                detail=None,
            ),
        ),
        (
            _EQUAL_TIMEOUT_FACTS,
            GateStep(
                kind=StepKind.WAIT,
                end=None,
                pid=4243,
                heal=None,
                counters=None,
                escalate=False,
                detail=None,
            ),
        ),
        (
            _claimed_facts(alive=False, runner_file=_LIVE_RUNNER_FILE),
            GateStep(
                kind=StepKind.HEAL,
                end=None,
                pid=4242,
                heal={
                    "local_suite_pid": 4242,
                    "local_suite_process_start_time": 11.0,
                    "local_suite_started_at": "runner-started-at",
                },
                counters=None,
                escalate=False,
                detail=None,
            ),
        ),
        (
            _claimed_facts(alive=False, runner_file=_WRONG_HEAD_RUNNER_FILE, result_reread=None),
            _orphan_step(GateCounters(orphan=1)),
        ),
        (
            _claimed_facts(alive=False, runner_file=_DEAD_RUNNER_FILE, result_reread=None),
            _orphan_step(GateCounters(orphan=1)),
        ),
        (
            _claimed_facts(alive=False, runner_file=None, result_reread=None),
            _orphan_step(GateCounters(orphan=1)),
        ),
        (
            _claimed_facts(
                counters=GateCounters(orphan=1),
                alive=False,
                runner_file=None,
                result_reread=None,
            ),
            _orphan_step(GateCounters(orphan=2)),
        ),
        (
            _claimed_facts(
                counters=GateCounters(orphan=2),
                alive=False,
                runner_file=None,
                result_reread=None,
            ),
            _orphan_step(GateCounters(orphan=3)),
        ),
        (
            _claimed_facts(
                counters=GateCounters(orphan=3),
                alive=False,
                runner_file=None,
                result_reread=None,
            ),
            _orphan_step(GateCounters(orphan=4), escalate=True),
        ),
    ],
    ids=[
        "alive-within-timeout",
        "alive-past-timeout",
        "age-exactly-at-timeout",
        "live-runner-file-on-claim-head",
        "runner-file-on-another-head",
        "dead-runner-file",
        "no-runner-file",
        "orphan-below-bound",
        "orphan-at-bound",
        "orphan-past-bound",
    ],
)
def test_decide_claim_no_result(facts, expected: GateStep) -> None:
    assert decide_claim(facts) == expected


def test_decide_claim_rejects_missing_facts() -> None:
    with pytest.raises(FactNotGathered, match="age_seconds"):
        decide_claim(_claimed_facts(alive=True, timeout_seconds=100))

    with pytest.raises(FactNotGathered, match="runner_file"):
        decide_claim(_claimed_facts(alive=False))

    with pytest.raises(FactNotGathered, match="result_reread"):
        decide_claim(_claimed_facts(alive=False, runner_file=None))

    with pytest.raises(FactNotGathered, match="base_sha_now"):
        decide_claim(_claimed_facts(result=SuiteResultFact(payload={"ok": True})))

    with pytest.raises(FactNotGathered, match="base_sha_now"):
        decide_claim(
            _claimed_facts(
                alive=False,
                runner_file=None,
                result_reread=SuiteResultFact(payload={"ok": False}),
            )
        )


def test_decide_claim_malformed_claim_pid_needs_no_liveness_fact() -> None:
    step = decide_claim(
        _claimed_facts(
            claim=_claim(pid=None),
            runner_file=None,
            result_reread=None,
        )
    )

    assert step == _orphan_step(GateCounters(orphan=1))


def test_heal_updates_falls_back_to_the_claim_started_at() -> None:
    runner_file = dataclasses.replace(_LIVE_RUNNER_FILE, started_at=None)

    assert heal_updates(runner_file, _claim()) == {
        "local_suite_pid": 4242,
        "local_suite_process_start_time": 11.0,
        "local_suite_started_at": "started-at",
    }


def test_suite_result_fact_ok_and_value_types_are_frozen() -> None:
    result = SuiteResultFact(payload={"ok": 1})
    step = decide_claim(_WAIT_FACTS)

    assert result.ok is True
    assert SuiteResultFact(payload={"ok": False}).ok is False
    for value in (result, _LIVE_RUNNER_FILE, _WAIT_FACTS, step):
        with pytest.raises(dataclasses.FrozenInstanceError):
            value.frozen = True  # type: ignore[attr-defined]
