"""Pure-decision tests for ``charlie_work.review_claim.decide``."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _escalation_reason_scan import _mechanical_escalation_reasons
from _review_claim_decide_tables import CLAIMABLE_ROWS, REAP_VIEW_ROWS
from _src_ast import parsed

from charlie_work.review_claim import (
    CLAIM_FIELDS,
    CapExhausted,
    ClaimPolicy,
    Claimed,
    DeathCause,
    DeployInterrupted,
    LaunchAbandoned,
    LaunchFailed,
    Launched,
    PacketBuilt,
    PolicyRequired,
    ReapView,
    ReviewerDied,
    VerdictMissed,
    VerdictRecorded,
    WentStale,
    cap_reached,
    claimable,
    reap_key,
    reap_view,
    step,
)
from charlie_work.verdict_parsing import (
    REVIEW_MISS_DIED_MID_SESSION,
    REVIEW_MISS_LAUNCH_FAILED,
    REVIEW_MISS_TURN_LIMIT,
)

FAILED_AT = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
REFUND_POLICY = ClaimPolicy(max_log_unreadable=3, max_api_errors=3)
REFUND_STEPS = (
    pytest.param((LaunchAbandoned(), None, None), id="launch_abandoned"),
    pytest.param((DeployInterrupted(), None, None), id="deploy_interrupted"),
    pytest.param(
        (ReviewerDied(DeathCause.THROTTLED, failed_at=FAILED_AT), "provider_throttled", None),
        id="reviewer_died_throttled",
    ),
    pytest.param(
        (
            ReviewerDied(DeathCause.LOG_UNREADABLE, failed_at=FAILED_AT),
            "review_log_unreadable",
            1,
        ),
        id="reviewer_died_log_unreadable",
    ),
    pytest.param(
        (
            ReviewerDied(DeathCause.PROVIDER_API_ERROR, failed_at=FAILED_AT),
            "provider_api_error",
            1,
        ),
        id="reviewer_died_provider_api_error",
    ),
)

CLAIMED_STEP = Claimed(at="T", issue_number=9, effort_arm="a", effort_used="x", turn_cap=1)
LAUNCHED_STEP = Launched(at="T", pid=1, process_start_time=None)
LAUNCH_FAILED_STEP = LaunchFailed(at="T", error="e")
OWNED_KEY_STEPS = REFUND_STEPS + (
    (CLAIMED_STEP, None, None),
    (LAUNCHED_STEP, None, None),
    (LAUNCH_FAILED_STEP, None, None),
    (ReviewerDied(DeathCause.NO_VERDICT, failed_at=FAILED_AT), None, None),
    (VerdictMissed("reason"), None, None),
    (VerdictRecorded(), None, None),
    (PacketBuilt(head="h"), None, None),
    (WentStale(stage="pending", failed_at=FAILED_AT), None, None),
    (CapExhausted(at="T"), None, None),
)
DISPATCH_STEP_ROWS = (
    (CLAIMED_STEP, "review_dispatch_status", "review_dispatch_pending"),
    (LAUNCHED_STEP, "reviewer_pid", 1),
    (LAUNCH_FAILED_STEP, "review_dispatch_error", "e"),
)


@pytest.mark.parametrize("refund_step", REFUND_STEPS)
def test_refund_decrements_a_positive_count(refund_step: Any) -> None:
    claim_step, expected_reason, expected_streak = refund_step
    record = {"review_dispatch_attempt_count": 3, "unrelated": "kept"}

    change = step(record, claim_step, REFUND_POLICY)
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
    assert change.reason == expected_reason
    assert change.streak == expected_streak


@pytest.mark.parametrize("refund_step", REFUND_STEPS)
def test_refund_never_goes_negative(refund_step: Any) -> None:
    claim_step, _, _ = refund_step
    change = step({"review_dispatch_attempt_count": 0}, claim_step, REFUND_POLICY)

    assert "review_dispatch_attempt_count" not in change.fields
    assert change.refunded is False


@pytest.mark.parametrize("refund_step", REFUND_STEPS)
def test_refund_never_creates_the_count_key(refund_step: Any) -> None:
    record = {"unrelated": "kept"}

    claim_step, _, _ = refund_step
    merged = step(record, claim_step, REFUND_POLICY).over(record)

    assert "review_dispatch_attempt_count" not in merged


@pytest.mark.parametrize("claim_step", REFUND_STEPS)
def test_step_never_mutates_its_input(claim_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 2, "nested": {"kept": True}}
    before = {"review_dispatch_attempt_count": 2, "nested": {"kept": True}}

    step_value, _, _ = claim_step
    step(record, step_value, REFUND_POLICY)

    assert record == before


@pytest.mark.parametrize("claim_step", REFUND_STEPS)
def test_over_returns_a_new_dict(claim_step: Any) -> None:
    record = {"review_dispatch_attempt_count": 2, "unrelated": "kept"}
    before = dict(record)

    step_value, _, _ = claim_step
    merged = step(record, step_value, REFUND_POLICY).over(record)

    assert merged is not record
    assert record == before
    assert merged["unrelated"] == "kept"


@pytest.mark.parametrize("step_value, key, expected", DISPATCH_STEP_ROWS)
def test_dispatch_step_rows(step_value, key, expected) -> None:
    change = step({"review_dispatch_attempt_count": 2}, step_value, REFUND_POLICY)
    assert change.fields[key] == expected


def test_claimed_with_no_issue_number_writes_no_issue_number_key() -> None:
    claimed = Claimed(at="T", issue_number=None, effort_arm=None, effort_used="x", turn_cap=1)
    assert "issue_number" not in step({}, claimed).fields


@pytest.mark.parametrize("claim_step", OWNED_KEY_STEPS)
def test_every_written_key_is_owned(claim_step: Any) -> None:
    change = step({"review_dispatch_attempt_count": 2}, claim_step[0], REFUND_POLICY)

    assert set(change.fields) <= CLAIM_FIELDS | {"issue_number"}


def _release_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "review_dispatch_status": None,
        "review_dispatch_pending_at": None,
        "review_dispatched_at": None,
        "review_dispatch_failed_at": None,
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }
    fields.update(overrides)
    return fields


def _failure_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "review_dispatch_status": "review_dispatch_failed",
        "review_dispatch_failed_at": FAILED_AT,
        "review_dispatch_pending_at": None,
        "review_dispatched_at": None,
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }
    fields.update(overrides)
    return fields


def _died_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatch_pending_at": None,
        "review_dispatched_at": FAILED_AT,
        "review_dispatch_failed_at": None,
        "reviewer_pid": 99999,
        "reviewer_process_start_time": 1.0,
        "review_dispatch_attempt_count": 2,
        "review_log_unreadable_streak": 0,
        "review_api_error_streak": 0,
        "review_turn_limit_summary_posted": False,
        "unrelated": "kept",
    }
    record.update(overrides)
    return record


def _died(cause: DeathCause) -> ReviewerDied:
    return ReviewerDied(cause, failed_at=FAILED_AT)


REVIEWER_DIED_ROWS = [
    pytest.param(
        _died_record(review_turn_limit_summary_posted=True),
        REFUND_POLICY,
        _died(DeathCause.THROTTLED),
        _failure_fields(review_log_unreadable_streak=0, review_api_error_streak=0),
        True,
        False,
        "provider_throttled_turn_limit_counted",
        None,
        id="throttled_turn_limit_counted",
    ),
    pytest.param(
        _died_record(review_turn_limit_summary_posted=False),
        REFUND_POLICY,
        _died(DeathCause.THROTTLED),
        _release_fields(
            review_dispatch_attempt_count=1,
            review_log_unreadable_streak=0,
            review_api_error_streak=0,
        ),
        False,
        True,
        "provider_throttled",
        None,
        id="throttled_refunded",
    ),
    pytest.param(
        _died_record(review_log_unreadable_streak=0),
        REFUND_POLICY,
        _died(DeathCause.LOG_UNREADABLE),
        _release_fields(review_dispatch_attempt_count=1, review_log_unreadable_streak=1),
        False,
        True,
        "review_log_unreadable",
        1,
        id="unreadable_from_zero_refunded",
    ),
    pytest.param(
        _died_record(review_log_unreadable_streak=2),
        REFUND_POLICY,
        _died(DeathCause.LOG_UNREADABLE),
        _release_fields(review_dispatch_attempt_count=1, review_log_unreadable_streak=3),
        False,
        True,
        "review_log_unreadable",
        3,
        id="unreadable_at_bound_refunded",
    ),
    pytest.param(
        _died_record(review_log_unreadable_streak=3),
        REFUND_POLICY,
        _died(DeathCause.LOG_UNREADABLE),
        _failure_fields(review_log_unreadable_streak=4),
        True,
        False,
        "review_log_persistently_unreadable",
        4,
        id="unreadable_past_bound_counted",
    ),
    pytest.param(
        _died_record(review_log_unreadable_streak=7),
        ClaimPolicy(max_log_unreadable=0, max_api_errors=3),
        _died(DeathCause.LOG_UNREADABLE),
        _release_fields(review_dispatch_attempt_count=1, review_log_unreadable_streak=8),
        False,
        True,
        "review_log_unreadable",
        8,
        id="unreadable_bound_zero_refunded",
    ),
    pytest.param(
        _died_record(review_api_error_streak=0),
        REFUND_POLICY,
        _died(DeathCause.PROVIDER_API_ERROR),
        _release_fields(
            review_dispatch_attempt_count=1,
            review_log_unreadable_streak=0,
            review_api_error_streak=1,
        ),
        False,
        True,
        "provider_api_error",
        1,
        id="api_error_below_bound_refunded",
    ),
    pytest.param(
        _died_record(review_api_error_streak=2),
        REFUND_POLICY,
        _died(DeathCause.PROVIDER_API_ERROR),
        _release_fields(
            review_dispatch_attempt_count=1,
            review_log_unreadable_streak=0,
            review_api_error_streak=3,
        ),
        False,
        True,
        "provider_api_error",
        3,
        id="api_error_at_bound_refunded",
    ),
    pytest.param(
        _died_record(review_api_error_streak=3),
        REFUND_POLICY,
        _died(DeathCause.PROVIDER_API_ERROR),
        _failure_fields(review_log_unreadable_streak=0, review_api_error_streak=4),
        True,
        False,
        "provider_api_error_counted",
        4,
        id="api_error_past_bound_counted",
    ),
    pytest.param(
        _died_record(review_api_error_streak=2),
        ClaimPolicy(max_log_unreadable=3, max_api_errors=0),
        _died(DeathCause.PROVIDER_API_ERROR),
        _failure_fields(review_log_unreadable_streak=0, review_api_error_streak=0),
        True,
        False,
        None,
        None,
        id="api_error_bound_zero_plain_death",
    ),
    pytest.param(
        _died_record(review_log_unreadable_streak=6, review_api_error_streak=5),
        REFUND_POLICY,
        _died(DeathCause.NO_VERDICT),
        _failure_fields(review_log_unreadable_streak=0, review_api_error_streak=0),
        True,
        False,
        None,
        None,
        id="no_verdict_counted",
    ),
]


@pytest.mark.parametrize(
    "record, policy, claim_step, expected_fields, expected_counted, "
    "expected_refunded, expected_reason, expected_streak",
    REVIEWER_DIED_ROWS,
)
def test_reviewer_died_table(
    record: dict[str, Any],
    policy: ClaimPolicy,
    claim_step: ReviewerDied,
    expected_fields: dict[str, Any],
    expected_counted: bool,
    expected_refunded: bool,
    expected_reason: str | None,
    expected_streak: int | None,
) -> None:
    change = step(record, claim_step, policy)

    assert dict(change.fields) == expected_fields
    assert change.counted is expected_counted
    assert change.refunded is expected_refunded
    assert change.reason == expected_reason
    assert change.streak == expected_streak


def test_reviewer_died_never_writes_number() -> None:
    cases = (
        (
            _died_record(number=100, review_turn_limit_summary_posted=True),
            REFUND_POLICY,
            _died(DeathCause.THROTTLED),
        ),
        (
            _died_record(number=100, review_log_unreadable_streak=3),
            REFUND_POLICY,
            _died(DeathCause.LOG_UNREADABLE),
        ),
        (
            _died_record(number=100, review_api_error_streak=3),
            REFUND_POLICY,
            _died(DeathCause.PROVIDER_API_ERROR),
        ),
        (_died_record(number=100), REFUND_POLICY, _died(DeathCause.NO_VERDICT)),
    )

    for record, policy, claim_step in cases:
        assert "number" not in step(record, claim_step, policy).fields


def test_reviewer_died_without_policy_raises() -> None:
    with pytest.raises(PolicyRequired):
        step({}, _died(DeathCause.NO_VERDICT))


def test_verdict_recorded_writes_exactly_seven_keys() -> None:
    record = {
        "review_dispatch_pending_at": "pending-at",
        "review_dispatched_at": "dispatched-at",
        "review_dispatch_failed_at": "failed-at",
    }

    change = step(record, VerdictRecorded())

    assert dict(change.fields) == {
        "review_dispatch_status": "review_dispatch_completed",
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
        "review_dispatch_attempt_count": 0,
        "review_log_unreadable_streak": 0,
        "review_api_error_streak": 0,
        "review_turn_limit_miss_streak": 0,
    }
    assert len(change.fields) == 7
    assert change.over(record)["review_dispatched_at"] == "dispatched-at"


PACKET_BUILT_ROWS = [
    pytest.param({}, "new-head", 0, 0, id="last_head_missing"),
    pytest.param(
        {"review_dispatch_attempt_last_head": "same-head"},
        "same-head",
        2,
        3,
        id="last_head_equal",
    ),
    pytest.param(
        {"review_dispatch_attempt_last_head": "old-head"},
        "new-head",
        0,
        0,
        id="last_head_different",
    ),
    pytest.param(
        {"review_dispatch_attempt_last_head": "old-head"},
        None,
        0,
        0,
        id="packet_head_none",
    ),
]


@pytest.mark.parametrize(
    "last_head_fields, head, expected_attempt_count, expected_miss_streak", PACKET_BUILT_ROWS
)
def test_packet_built_resets_only_on_a_new_head(
    last_head_fields: dict[str, Any],
    head: str | None,
    expected_attempt_count: int,
    expected_miss_streak: int,
) -> None:
    record = {
        "review_dispatch_attempt_count": 2,
        "review_turn_limit_miss_streak": 3,
        "review_log_unreadable_streak": 4,
        "review_api_error_streak": 5,
        **last_head_fields,
    }

    change = step(record, PacketBuilt(head))

    assert dict(change.fields) == {
        "review_dispatch_attempt_count": expected_attempt_count,
        "review_dispatch_attempt_last_head": head,
        "review_log_unreadable_streak": 0,
        "review_api_error_streak": 0,
        "review_turn_limit_miss_streak": expected_miss_streak,
    }


VERDICT_MISSED_ROWS = [
    pytest.param(REVIEW_MISS_TURN_LIMIT, 0, 1, True, id="turn_limit_prior_zero"),
    pytest.param(REVIEW_MISS_TURN_LIMIT, 2, 3, True, id="turn_limit_prior_two"),
    pytest.param(REVIEW_MISS_LAUNCH_FAILED, 0, 0, False, id="launch_failed_prior_zero"),
    pytest.param(REVIEW_MISS_LAUNCH_FAILED, 2, 2, False, id="launch_failed_prior_two"),
    pytest.param(REVIEW_MISS_DIED_MID_SESSION, 0, 0, True, id="died_mid_session_prior_zero"),
    pytest.param(REVIEW_MISS_DIED_MID_SESSION, 2, 2, True, id="died_mid_session_prior_two"),
]


@pytest.mark.parametrize(
    "reason, prior_streak, expected_streak, expected_summary_posted", VERDICT_MISSED_ROWS
)
def test_verdict_missed_table(
    reason: str, prior_streak: int, expected_streak: int, expected_summary_posted: bool
) -> None:
    change = step(
        {"review_turn_limit_miss_streak": prior_streak},
        VerdictMissed(reason),
    )

    assert dict(change.fields) == {
        "review_miss_summary_posted": True,
        "review_turn_limit_summary_posted": expected_summary_posted,
        "review_turn_limit_miss_streak": expected_streak,
    }
    assert change.streak == expected_streak


@pytest.mark.parametrize(
    "record, started_at, expected",
    [
        pytest.param(
            {"review_dispatched_at": "dispatched-at", "review_exec_resume_count": 2},
            "started-at",
            "dispatched-at|started-at|2",
            id="with_resume_count",
        ),
        pytest.param(
            {"review_dispatched_at": "dispatched-at"},
            "started-at",
            "dispatched-at|started-at|0",
            id="without_resume_count",
        ),
        pytest.param({}, "started-at", "None|started-at|0", id="dispatched_at_missing"),
    ],
)
def test_reap_key_format(record: dict[str, Any], started_at: str, expected: str) -> None:
    assert reap_key(record, started_at) == expected


@pytest.mark.parametrize(
    "stage, expected_keys",
    [
        pytest.param(
            "pending",
            {
                "review_dispatch_status",
                "review_dispatch_failed_at",
                "review_dispatch_pending_at",
                "reviewer_pid",
                "reviewer_process_start_time",
            },
            id="pending",
        ),
        pytest.param(
            "dispatched",
            {
                "review_dispatch_status",
                "review_dispatch_failed_at",
                "review_dispatched_at",
                "reviewer_pid",
                "reviewer_process_start_time",
            },
            id="dispatched",
        ),
        pytest.param(
            "unclaimed",
            {
                "review_dispatch_status",
                "review_dispatch_failed_at",
                "review_dispatch_pending_at",
                "review_dispatched_at",
                "reviewer_pid",
                "reviewer_process_start_time",
            },
            id="unclaimed",
        ),
    ],
)
def test_went_stale_key_sets(stage: Any, expected_keys: set[str]) -> None:
    change = step({}, WentStale(stage, failed_at=FAILED_AT))

    expected = {key: None for key in expected_keys}
    expected["review_dispatch_status"] = "review_dispatch_failed"
    expected["review_dispatch_failed_at"] = FAILED_AT
    assert dict(change.fields) == expected
    if stage == "pending":
        assert "review_dispatched_at" not in change.fields
    if stage == "dispatched":
        assert "review_dispatch_pending_at" not in change.fields


NOW = datetime.now(UTC)
CLAIMABLE_POLICY = ClaimPolicy(max_attempts=3, max_turn_limit_misses=2)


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
    """Name pinned for the collect-only gate (#1538); asserts decide.py's exact import set."""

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
        "charlie_work.verdict_parsing",
        "collections.abc",
        "datetime",
        "typing",
    }
