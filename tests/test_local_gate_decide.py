"""Pure abort-streak decisions for the local merge gate."""

from __future__ import annotations

import dataclasses

import pytest

from charlie_work.local_gate.decide import AbortStep, decide_left_approved
from charlie_work.local_gate.model import DEFAULT_BOUNDS, AbortStreak, GateBounds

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
