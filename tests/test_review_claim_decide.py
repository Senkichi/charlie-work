"""Pure-decision tests for ``charlie_work.review_claim.decide``."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _escalation_reason_scan import _mechanical_escalation_reasons
from _src_ast import parsed

from charlie_work.review_claim import (
    CLAIM_FIELDS,
    CapExhausted,
    ClaimPolicy,
    DeployInterrupted,
    LaunchAbandoned,
    ReapView,
    cap_reached,
    claimable,
    reap_view,
    step,
)

REFUND_STEPS = (
    pytest.param(LaunchAbandoned(), id="launch_abandoned"),
    pytest.param(DeployInterrupted(), id="deploy_interrupted"),
)


@pytest.mark.parametrize("refund_step", REFUND_STEPS)
def test_refund_decrements_a_positive_count(refund_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 3, "unrelated": "kept"}

    change = step(record, refund_step)
    merged = change.over(record)

    assert merged["review_dispatch_attempt_count"] == 2
    assert merged["unrelated"] == "kept"
    for key in (
        "review_dispatch_status",
        "review_dispatch_pending_at",
        "review_dispatched_at",
        "review_dispatch_failed_at",
        "reviewer_pid",
        "reviewer_process_start_time",
    ):
        assert merged[key] is None
    assert change.refunded is True
    assert change.counted is False
    assert change.reason is None
    assert change.streak is None


@pytest.mark.parametrize("refund_step", REFUND_STEPS)
def test_refund_never_goes_negative(refund_step: Any) -> None:
    change = step({"review_dispatch_attempt_count": 0}, refund_step)

    assert "review_dispatch_attempt_count" not in change.fields
    assert change.refunded is False


@pytest.mark.parametrize("refund_step", REFUND_STEPS)
def test_refund_never_creates_the_count_key(refund_step: Any) -> None:
    record = {"unrelated": "kept"}

    merged = step(record, refund_step).over(record)

    assert "review_dispatch_attempt_count" not in merged


@pytest.mark.parametrize("claim_step", REFUND_STEPS)
def test_step_never_mutates_its_input(claim_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 2, "nested": {"kept": True}}
    before = {"review_dispatch_attempt_count": 2, "nested": {"kept": True}}

    step(record, claim_step)

    assert record == before


@pytest.mark.parametrize("claim_step", REFUND_STEPS)
def test_over_returns_a_new_dict(claim_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 2, "unrelated": "kept"}
    before = dict(record)

    merged = step(record, claim_step).over(record)

    assert merged is not record
    assert record == before
    assert merged["unrelated"] == "kept"


@pytest.mark.parametrize("claim_step", REFUND_STEPS)
def test_every_written_key_is_owned(claim_step: Any) -> None:
    change = step({"review_dispatch_attempt_count": 2}, claim_step)

    assert set(change.fields) <= CLAIM_FIELDS


NOW = datetime.now(UTC)
CLAIMABLE_POLICY = ClaimPolicy(max_attempts=3, max_turn_limit_misses=2)

# stage x timestamp age x liveness x caps; expectations written out per row.
CLAIMABLE_ROWS = [
    ("none", 4, False, "below", True),
    ("none", 4, False, "attempt", False),
    ("none", 4, False, "miss", False),
    ("none", 4, False, "both", False),
    ("none", 4, True, "below", True),
    ("none", 4, True, "attempt", False),
    ("none", 4, True, "miss", False),
    ("none", 4, True, "both", False),
    ("none", 6, False, "below", True),
    ("none", 6, False, "attempt", False),
    ("none", 6, False, "miss", False),
    ("none", 6, False, "both", False),
    ("none", 6, True, "below", True),
    ("none", 6, True, "attempt", False),
    ("none", 6, True, "miss", False),
    ("none", 6, True, "both", False),
    ("none", 14, False, "below", True),
    ("none", 14, False, "attempt", False),
    ("none", 14, False, "miss", False),
    ("none", 14, False, "both", False),
    ("none", 14, True, "below", True),
    ("none", 14, True, "attempt", False),
    ("none", 14, True, "miss", False),
    ("none", 14, True, "both", False),
    ("none", 16, False, "below", True),
    ("none", 16, False, "attempt", False),
    ("none", 16, False, "miss", False),
    ("none", 16, False, "both", False),
    ("none", 16, True, "below", True),
    ("none", 16, True, "attempt", False),
    ("none", 16, True, "miss", False),
    ("none", 16, True, "both", False),
    ("none", "missing", False, "below", True),
    ("none", "missing", False, "attempt", False),
    ("none", "missing", False, "miss", False),
    ("none", "missing", False, "both", False),
    ("none", "missing", True, "below", True),
    ("none", "missing", True, "attempt", False),
    ("none", "missing", True, "miss", False),
    ("none", "missing", True, "both", False),
    ("none", "malformed", False, "below", True),
    ("none", "malformed", False, "attempt", False),
    ("none", "malformed", False, "miss", False),
    ("none", "malformed", False, "both", False),
    ("none", "malformed", True, "below", True),
    ("none", "malformed", True, "attempt", False),
    ("none", "malformed", True, "miss", False),
    ("none", "malformed", True, "both", False),
    ("completed", 4, False, "below", True),
    ("completed", 4, False, "attempt", False),
    ("completed", 4, False, "miss", False),
    ("completed", 4, False, "both", False),
    ("completed", 4, True, "below", True),
    ("completed", 4, True, "attempt", False),
    ("completed", 4, True, "miss", False),
    ("completed", 4, True, "both", False),
    ("completed", 6, False, "below", True),
    ("completed", 6, False, "attempt", False),
    ("completed", 6, False, "miss", False),
    ("completed", 6, False, "both", False),
    ("completed", 6, True, "below", True),
    ("completed", 6, True, "attempt", False),
    ("completed", 6, True, "miss", False),
    ("completed", 6, True, "both", False),
    ("completed", 14, False, "below", True),
    ("completed", 14, False, "attempt", False),
    ("completed", 14, False, "miss", False),
    ("completed", 14, False, "both", False),
    ("completed", 14, True, "below", True),
    ("completed", 14, True, "attempt", False),
    ("completed", 14, True, "miss", False),
    ("completed", 14, True, "both", False),
    ("completed", 16, False, "below", True),
    ("completed", 16, False, "attempt", False),
    ("completed", 16, False, "miss", False),
    ("completed", 16, False, "both", False),
    ("completed", 16, True, "below", True),
    ("completed", 16, True, "attempt", False),
    ("completed", 16, True, "miss", False),
    ("completed", 16, True, "both", False),
    ("completed", "missing", False, "below", True),
    ("completed", "missing", False, "attempt", False),
    ("completed", "missing", False, "miss", False),
    ("completed", "missing", False, "both", False),
    ("completed", "missing", True, "below", True),
    ("completed", "missing", True, "attempt", False),
    ("completed", "missing", True, "miss", False),
    ("completed", "missing", True, "both", False),
    ("completed", "malformed", False, "below", True),
    ("completed", "malformed", False, "attempt", False),
    ("completed", "malformed", False, "miss", False),
    ("completed", "malformed", False, "both", False),
    ("completed", "malformed", True, "below", True),
    ("completed", "malformed", True, "attempt", False),
    ("completed", "malformed", True, "miss", False),
    ("completed", "malformed", True, "both", False),
    ("pending", 4, False, "below", False),
    ("pending", 4, False, "attempt", False),
    ("pending", 4, False, "miss", False),
    ("pending", 4, False, "both", False),
    ("pending", 4, True, "below", False),
    ("pending", 4, True, "attempt", False),
    ("pending", 4, True, "miss", False),
    ("pending", 4, True, "both", False),
    ("pending", 6, False, "below", True),
    ("pending", 6, False, "attempt", False),
    ("pending", 6, False, "miss", False),
    ("pending", 6, False, "both", False),
    ("pending", 6, True, "below", True),
    ("pending", 6, True, "attempt", False),
    ("pending", 6, True, "miss", False),
    ("pending", 6, True, "both", False),
    ("pending", 14, False, "below", True),
    ("pending", 14, False, "attempt", False),
    ("pending", 14, False, "miss", False),
    ("pending", 14, False, "both", False),
    ("pending", 14, True, "below", True),
    ("pending", 14, True, "attempt", False),
    ("pending", 14, True, "miss", False),
    ("pending", 14, True, "both", False),
    ("pending", 16, False, "below", True),
    ("pending", 16, False, "attempt", False),
    ("pending", 16, False, "miss", False),
    ("pending", 16, False, "both", False),
    ("pending", 16, True, "below", True),
    ("pending", 16, True, "attempt", False),
    ("pending", 16, True, "miss", False),
    ("pending", 16, True, "both", False),
    ("pending", "missing", False, "below", True),
    ("pending", "missing", False, "attempt", False),
    ("pending", "missing", False, "miss", False),
    ("pending", "missing", False, "both", False),
    ("pending", "missing", True, "below", True),
    ("pending", "missing", True, "attempt", False),
    ("pending", "missing", True, "miss", False),
    ("pending", "missing", True, "both", False),
    ("pending", "malformed", False, "below", True),
    ("pending", "malformed", False, "attempt", False),
    ("pending", "malformed", False, "miss", False),
    ("pending", "malformed", False, "both", False),
    ("pending", "malformed", True, "below", True),
    ("pending", "malformed", True, "attempt", False),
    ("pending", "malformed", True, "miss", False),
    ("pending", "malformed", True, "both", False),
    ("dispatched", 4, False, "below", False),
    ("dispatched", 4, False, "attempt", False),
    ("dispatched", 4, False, "miss", False),
    ("dispatched", 4, False, "both", False),
    ("dispatched", 4, True, "below", False),
    ("dispatched", 4, True, "attempt", False),
    ("dispatched", 4, True, "miss", False),
    ("dispatched", 4, True, "both", False),
    ("dispatched", 6, False, "below", False),
    ("dispatched", 6, False, "attempt", False),
    ("dispatched", 6, False, "miss", False),
    ("dispatched", 6, False, "both", False),
    ("dispatched", 6, True, "below", False),
    ("dispatched", 6, True, "attempt", False),
    ("dispatched", 6, True, "miss", False),
    ("dispatched", 6, True, "both", False),
    ("dispatched", 14, False, "below", False),
    ("dispatched", 14, False, "attempt", False),
    ("dispatched", 14, False, "miss", False),
    ("dispatched", 14, False, "both", False),
    ("dispatched", 14, True, "below", False),
    ("dispatched", 14, True, "attempt", False),
    ("dispatched", 14, True, "miss", False),
    ("dispatched", 14, True, "both", False),
    ("dispatched", 16, False, "below", True),
    ("dispatched", 16, False, "attempt", False),
    ("dispatched", 16, False, "miss", False),
    ("dispatched", 16, False, "both", False),
    ("dispatched", 16, True, "below", False),
    ("dispatched", 16, True, "attempt", False),
    ("dispatched", 16, True, "miss", False),
    ("dispatched", 16, True, "both", False),
    ("dispatched", "missing", False, "below", True),
    ("dispatched", "missing", False, "attempt", False),
    ("dispatched", "missing", False, "miss", False),
    ("dispatched", "missing", False, "both", False),
    ("dispatched", "missing", True, "below", False),
    ("dispatched", "missing", True, "attempt", False),
    ("dispatched", "missing", True, "miss", False),
    ("dispatched", "missing", True, "both", False),
    ("dispatched", "malformed", False, "below", True),
    ("dispatched", "malformed", False, "attempt", False),
    ("dispatched", "malformed", False, "miss", False),
    ("dispatched", "malformed", False, "both", False),
    ("dispatched", "malformed", True, "below", False),
    ("dispatched", "malformed", True, "attempt", False),
    ("dispatched", "malformed", True, "miss", False),
    ("dispatched", "malformed", True, "both", False),
    ("failed", 4, False, "below", False),
    ("failed", 4, False, "attempt", False),
    ("failed", 4, False, "miss", False),
    ("failed", 4, False, "both", False),
    ("failed", 4, True, "below", False),
    ("failed", 4, True, "attempt", False),
    ("failed", 4, True, "miss", False),
    ("failed", 4, True, "both", False),
    ("failed", 6, False, "below", True),
    ("failed", 6, False, "attempt", False),
    ("failed", 6, False, "miss", False),
    ("failed", 6, False, "both", False),
    ("failed", 6, True, "below", True),
    ("failed", 6, True, "attempt", False),
    ("failed", 6, True, "miss", False),
    ("failed", 6, True, "both", False),
    ("failed", 14, False, "below", True),
    ("failed", 14, False, "attempt", False),
    ("failed", 14, False, "miss", False),
    ("failed", 14, False, "both", False),
    ("failed", 14, True, "below", True),
    ("failed", 14, True, "attempt", False),
    ("failed", 14, True, "miss", False),
    ("failed", 14, True, "both", False),
    ("failed", 16, False, "below", True),
    ("failed", 16, False, "attempt", False),
    ("failed", 16, False, "miss", False),
    ("failed", 16, False, "both", False),
    ("failed", 16, True, "below", True),
    ("failed", 16, True, "attempt", False),
    ("failed", 16, True, "miss", False),
    ("failed", 16, True, "both", False),
    ("failed", "missing", False, "below", True),
    ("failed", "missing", False, "attempt", False),
    ("failed", "missing", False, "miss", False),
    ("failed", "missing", False, "both", False),
    ("failed", "missing", True, "below", True),
    ("failed", "missing", True, "attempt", False),
    ("failed", "missing", True, "miss", False),
    ("failed", "missing", True, "both", False),
    ("failed", "malformed", False, "below", True),
    ("failed", "malformed", False, "attempt", False),
    ("failed", "malformed", False, "miss", False),
    ("failed", "malformed", False, "both", False),
    ("failed", "malformed", True, "below", True),
    ("failed", "malformed", True, "attempt", False),
    ("failed", "malformed", True, "miss", False),
    ("failed", "malformed", True, "both", False),
    ("unknown", 4, False, "below", True),
    ("unknown", 4, False, "attempt", False),
    ("unknown", 4, False, "miss", False),
    ("unknown", 4, False, "both", False),
    ("unknown", 4, True, "below", True),
    ("unknown", 4, True, "attempt", False),
    ("unknown", 4, True, "miss", False),
    ("unknown", 4, True, "both", False),
    ("unknown", 6, False, "below", True),
    ("unknown", 6, False, "attempt", False),
    ("unknown", 6, False, "miss", False),
    ("unknown", 6, False, "both", False),
    ("unknown", 6, True, "below", True),
    ("unknown", 6, True, "attempt", False),
    ("unknown", 6, True, "miss", False),
    ("unknown", 6, True, "both", False),
    ("unknown", 14, False, "below", True),
    ("unknown", 14, False, "attempt", False),
    ("unknown", 14, False, "miss", False),
    ("unknown", 14, False, "both", False),
    ("unknown", 14, True, "below", True),
    ("unknown", 14, True, "attempt", False),
    ("unknown", 14, True, "miss", False),
    ("unknown", 14, True, "both", False),
    ("unknown", 16, False, "below", True),
    ("unknown", 16, False, "attempt", False),
    ("unknown", 16, False, "miss", False),
    ("unknown", 16, False, "both", False),
    ("unknown", 16, True, "below", True),
    ("unknown", 16, True, "attempt", False),
    ("unknown", 16, True, "miss", False),
    ("unknown", 16, True, "both", False),
    ("unknown", "missing", False, "below", True),
    ("unknown", "missing", False, "attempt", False),
    ("unknown", "missing", False, "miss", False),
    ("unknown", "missing", False, "both", False),
    ("unknown", "missing", True, "below", True),
    ("unknown", "missing", True, "attempt", False),
    ("unknown", "missing", True, "miss", False),
    ("unknown", "missing", True, "both", False),
    ("unknown", "malformed", False, "below", True),
    ("unknown", "malformed", False, "attempt", False),
    ("unknown", "malformed", False, "miss", False),
    ("unknown", "malformed", False, "both", False),
    ("unknown", "malformed", True, "below", True),
    ("unknown", "malformed", True, "attempt", False),
    ("unknown", "malformed", True, "miss", False),
    ("unknown", "malformed", True, "both", False),
]

REAP_VIEW_ROWS = [
    ("pending", 4, False, False, False, False),
    ("pending", 4, False, True, False, False),
    ("pending", 4, True, False, False, False),
    ("pending", 4, True, True, False, False),
    ("pending", 6, False, False, True, True),
    ("pending", 6, False, True, True, True),
    ("pending", 6, True, False, True, True),
    ("pending", 6, True, True, True, True),
    ("pending", 14, False, False, True, True),
    ("pending", 14, False, True, True, True),
    ("pending", 14, True, False, True, True),
    ("pending", 14, True, True, True, True),
    ("pending", 16, False, False, True, True),
    ("pending", 16, False, True, True, True),
    ("pending", 16, True, False, True, True),
    ("pending", 16, True, True, True, True),
    ("pending", "missing", False, False, False, False),
    ("pending", "missing", False, True, False, False),
    ("pending", "missing", True, False, False, False),
    ("pending", "missing", True, True, False, False),
    ("pending", "malformed", False, False, True, True),
    ("pending", "malformed", False, True, True, True),
    ("pending", "malformed", True, False, True, True),
    ("pending", "malformed", True, True, True, True),
    ("dispatched", 4, False, False, False, False),
    ("dispatched", 4, False, True, False, False),
    ("dispatched", 4, True, False, False, False),
    ("dispatched", 4, True, True, False, False),
    ("dispatched", 6, False, False, True, True),
    ("dispatched", 6, False, True, True, False),
    ("dispatched", 6, True, False, True, False),
    ("dispatched", 6, True, True, True, False),
    ("dispatched", 14, False, False, True, True),
    ("dispatched", 14, False, True, True, False),
    ("dispatched", 14, True, False, True, False),
    ("dispatched", 14, True, True, True, False),
    ("dispatched", 16, False, False, True, True),
    ("dispatched", 16, False, True, True, False),
    ("dispatched", 16, True, False, True, False),
    ("dispatched", 16, True, True, True, False),
    ("dispatched", "missing", False, False, False, False),
    ("dispatched", "missing", False, True, False, False),
    ("dispatched", "missing", True, False, False, False),
    ("dispatched", "missing", True, True, False, False),
    ("dispatched", "malformed", False, False, True, True),
    ("dispatched", "malformed", False, True, True, False),
    ("dispatched", "malformed", True, False, True, False),
    ("dispatched", "malformed", True, True, True, False),
]


def _timestamp(age: int | str) -> str | None:
    if age == "missing":
        return None
    if age == "malformed":
        return "not a timestamp"
    assert isinstance(age, int)
    return (NOW - timedelta(minutes=age)).isoformat().replace("+00:00", "Z")


def _claimable_record(stage: str, age: int | str, caps: str) -> dict[str, Any]:
    count, streak = {"below": (1, 1), "attempt": (3, 1), "miss": (1, 2), "both": (3, 2)}[caps]
    record: dict[str, Any] = {
        "review_dispatch_attempt_count": count,
        "review_turn_limit_miss_streak": streak,
    }
    if stage != "none":
        record["review_dispatch_status"] = f"review_dispatch_{stage}"
    timestamp = _timestamp(age)
    if stage == "pending":
        record["review_dispatch_pending_at"] = timestamp
    elif stage == "dispatched":
        record["review_dispatched_at"] = timestamp
    elif stage == "failed":
        record["review_dispatch_failed_at"] = timestamp
    return record


@pytest.mark.parametrize("stage, age, alive, caps, expected", CLAIMABLE_ROWS)
def test_claimable_table(
    stage: str, age: int | str, alive: bool, caps: str, expected: bool
) -> None:
    record = _claimable_record(stage, age, caps)

    assert claimable(record, CLAIMABLE_POLICY, now=NOW, is_alive=lambda: alive) is expected


@pytest.mark.parametrize(
    "stage, caps, expected_calls",
    [
        ("none", "below", 0),
        ("completed", "below", 0),
        ("pending", "below", 0),
        ("failed", "below", 0),
        ("unknown", "below", 0),
        ("dispatched", "below", 1),
        ("dispatched", "attempt", 0),
        ("dispatched", "miss", 0),
        ("dispatched", "both", 0),
    ],
)
def test_claimable_probes_liveness_only_for_a_dispatched_claim_below_both_caps(
    stage: str, caps: str, expected_calls: int
) -> None:
    calls: list[bool] = []

    def probe() -> bool:
        calls.append(True)
        return False

    record = _claimable_record(stage, 4, caps)
    claimable(record, CLAIMABLE_POLICY, now=NOW, is_alive=probe)

    assert len(calls) == expected_calls


def _reap_record(stage: str, age: int | str) -> dict[str, Any]:
    timestamp = _timestamp(age)
    if stage == "pending":
        return {
            "review_dispatch_status": "review_dispatch_pending",
            "review_dispatch_pending_at": timestamp,
        }
    return {
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": timestamp,
    }


@pytest.mark.parametrize(
    "stage, age, alive, sidecar_fresh, expected_stale, expected_would_reap",
    REAP_VIEW_ROWS,
)
def test_reap_view_table(
    stage: str,
    age: int | str,
    alive: bool,
    sidecar_fresh: bool,
    expected_stale: bool,
    expected_would_reap: bool,
) -> None:
    record = _reap_record(stage, age)

    view = reap_view(record, now=NOW, is_alive=lambda: alive, sidecar_fresh=sidecar_fresh)

    assert view == ReapView(
        stage=stage,
        claim_at=_timestamp(age),
        stale=expected_stale,
        would_reap=expected_would_reap,
    )


@pytest.mark.parametrize(
    "status, expected_calls, expect_none",
    [
        ("review_dispatch_pending", 0, False),
        ("review_dispatch_dispatched", 1, False),
        (None, 0, True),
        ("review_dispatch_completed", 0, True),
        ("review_dispatch_failed", 0, True),
        ("review_dispatch_unknown", 0, True),
    ],
)
def test_reap_view_probe_counts(
    status: str | None, expected_calls: int, expect_none: bool
) -> None:
    calls: list[bool] = []

    def probe() -> bool:
        calls.append(True)
        return False

    record: dict[str, Any] = {}
    if status is not None:
        record["review_dispatch_status"] = status
    if status == "review_dispatch_pending":
        record["review_dispatch_pending_at"] = _timestamp(4)
    elif status == "review_dispatch_dispatched":
        record["review_dispatched_at"] = _timestamp(4)

    view = reap_view(record, now=NOW, is_alive=probe)

    assert len(calls) == expected_calls
    assert (view is None) is expect_none


def test_cap_reached_precedence() -> None:
    policy = ClaimPolicy(max_attempts=3, max_turn_limit_misses=2)
    both = {"review_dispatch_attempt_count": 3, "review_turn_limit_miss_streak": 2}
    assert cap_reached(both, policy) == "max_consecutive_turn_limit_misses_exceeded"

    attempts_only = {"review_dispatch_attempt_count": 3, "review_turn_limit_miss_streak": 1}
    assert cap_reached(attempts_only, policy) == "max_review_dispatch_attempts_exceeded"

    miss_disabled = ClaimPolicy(max_attempts=3, max_turn_limit_misses=0)
    assert cap_reached({"review_turn_limit_miss_streak": 99}, miss_disabled) is None
    assert cap_reached({"review_dispatch_attempt_count": 1}, policy) is None


def test_cap_exhausted_fields_match_the_pr_extra_literal() -> None:
    assert list(step({}, CapExhausted("T")).fields.items()) == [
        ("review_dispatch_status", "review_dispatch_failed"),
        ("review_dispatch_failed_at", "T"),
        ("review_dispatch_pending_at", None),
        ("review_dispatched_at", None),
        ("reviewer_pid", None),
        ("reviewer_process_start_time", None),
    ]
    change = step({}, CapExhausted("T"))
    assert change.counted is True
    assert change.refunded is False


def test_cap_reached_reasons_are_visible_to_the_escalation_reason_scan() -> None:
    literals, descriptors = _mechanical_escalation_reasons()

    assert "max_consecutive_turn_limit_misses_exceeded" in literals
    assert "max_review_dispatch_attempts_exceeded" in literals
    assert not [descriptor for descriptor in descriptors if "cap_reached" in descriptor]


def test_decide_imports_only_model_and_state() -> None:
    decide_path = (
        Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "review_claim" / "decide.py"
    )
    tree = parsed(decide_path)
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level and (node.module or "") == "model":
                modules = {"charlie_work.review_claim.model"}
            elif node.level:
                modules = {f"{'.' * node.level}{node.module or ''}"}
            else:
                modules = {node.module or ""}
        else:
            continue
        imports.update(modules)

    assert imports == {
        "charlie_work.review_claim.model",
        "charlie_work.state",
        "collections.abc",
        "datetime",
        "typing",
    }
