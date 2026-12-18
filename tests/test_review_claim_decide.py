"""Pure-decision tests for ``charlie_work.review_claim.decide``."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

import pytest

from charlie_work.config import ReviewDispatchConfig
from charlie_work.review_claim import (
    CLAIM_FIELDS,
    ClaimPolicy,
    Claimed,
    DeployInterrupted,
    LaunchAbandoned,
    step,
)

REFUND_STEPS = (
    pytest.param(LaunchAbandoned(), id="launch_abandoned"),
    pytest.param(DeployInterrupted(), id="deploy_interrupted"),
)
ALL_STEPS = (
    pytest.param(
        Claimed(
            at="2026-02-03T04:05:06Z",
            issue_number=10,
            effort_arm="arm-a",
            effort_used="high",
            turn_cap=40,
        ),
        id="claimed",
    ),
    *REFUND_STEPS,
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


def test_claimed_then_launch_abandoned_restores_the_count() -> None:
    record = {"review_dispatch_attempt_count": 2}

    claimed = step(
        record,
        Claimed(
            at="2026-02-03T04:05:06Z",
            issue_number=10,
            effort_arm=None,
            effort_used="",
            turn_cap=40,
        ),
    ).over(record)
    assert claimed["review_dispatch_attempt_count"] == 3

    restored = step(claimed, LaunchAbandoned()).over(claimed)

    assert restored["review_dispatch_attempt_count"] == 2


@pytest.mark.parametrize("claim_step", ALL_STEPS)
def test_step_never_mutates_its_input(claim_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 2, "nested": {"kept": True}}
    before = {"review_dispatch_attempt_count": 2, "nested": {"kept": True}}

    step(record, claim_step)

    assert record == before


@pytest.mark.parametrize("claim_step", ALL_STEPS)
def test_over_returns_a_new_dict(claim_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 2, "unrelated": "kept"}
    before = dict(record)

    merged = step(record, claim_step).over(record)

    assert merged is not record
    assert record == before
    assert merged["unrelated"] == "kept"


@pytest.mark.parametrize("claim_step", ALL_STEPS)
def test_every_written_key_is_owned(claim_step: Any) -> None:
    change = step({"review_dispatch_attempt_count": 2}, claim_step)

    assert set(change.fields) <= CLAIM_FIELDS | {"issue_number"}


def test_policy_from_config_maps_the_four_knobs() -> None:
    cfg = ReviewDispatchConfig(
        max_review_dispatch_attempts=7,
        max_consecutive_turn_limit_misses=6,
        max_consecutive_review_log_unreadable=5,
        max_consecutive_review_api_errors=4,
    )

    assert ClaimPolicy.from_config(cfg) == ClaimPolicy(
        max_attempts=7,
        max_turn_limit_misses=6,
        max_log_unreadable=5,
        max_api_errors=4,
    )


def test_decide_imports_only_model_and_state() -> None:
    decide_path = (
        Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "review_claim" / "decide.py"
    )
    tree = ast.parse(decide_path.read_text(encoding="utf-8"), filename=str(decide_path))
    project_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                modules = {node.module or ""}
            else:
                modules = {node.module or ""}
        else:
            continue
        project_imports.update(
            module for module in modules if module.split(".", 1)[0] not in sys.stdlib_module_names
        )

    assert project_imports == {"charlie_work.review_claim.model", "charlie_work.state"}
