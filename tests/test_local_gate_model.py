"""The local merge gate's typed claim codec."""

from __future__ import annotations

import dataclasses
import inspect
from datetime import UTC, datetime
from typing import Any

import pytest

from charlie_work.local_gate.model import (
    ABORT_STREAK_KEYS,
    ABORT_STREAK_LIMIT,
    CLAIM_KEYS,
    CLEARED_CLAIM,
    COUNTER_KEYS,
    DEFAULT_BOUNDS,
    GATE_UNESCALATE_KEYS,
    LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES,
    MAX_ORPHANS,
    MAX_RESYNCS,
    PASSED_KEYS,
    AbortStreak,
    GateBounds,
    GateClaim,
    GateCounters,
    GateState,
    RelaunchReason,
    abort_streak_updates,
    claim_updates,
    decode_gate,
)
from charlie_work.workflow import OrchestratorApp


def _state(
    *,
    claim: GateClaim | None = None,
    counters: GateCounters | None = None,
    passed_head: str | None = None,
    passed_base: str | None = None,
    abort_streak: AbortStreak | None = None,
) -> GateState:
    return GateState(
        claim=claim,
        counters=counters or GateCounters(),
        passed_head=passed_head,
        passed_base=passed_base,
        abort_streak=abort_streak or AbortStreak(),
    )


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (
            {},
            _state(),
        ),
        (
            {"local_suite_pid": 123, "local_suite_head": "abc123"},
            _state(
                claim=GateClaim(
                    pid=123,
                    process_start_time=None,
                    started_at=None,
                    log=None,
                    gate_dir=None,
                    head="abc123",
                    base_sha=None,
                    argv=None,
                )
            ),
        ),
        (
            {
                "local_suite_pid": None,
                "local_suite_process_start_time": None,
                "local_suite_started_at": None,
                "local_suite_log": None,
                "local_suite_gate_dir": None,
                "local_suite_head": None,
                "local_suite_base_sha": None,
                "local_suite_argv": None,
                "local_suite_resync_count": None,
                "local_suite_orphan_count": None,
                "local_suite_infra_relaunch_count": None,
                "local_suite_passed_head": None,
                "local_suite_passed_base": None,
                "local_gate_abort_streak": None,
                "local_gate_abort_streak_patch_id": None,
            },
            _state(),
        ),
        (
            {
                "local_suite_pid": 123,
                "local_suite_resync_count": "abc",
                "local_suite_orphan_count": "abc",
                "local_suite_infra_relaunch_count": "abc",
                "local_gate_abort_streak": "abc",
            },
            _state(
                claim=GateClaim(
                    pid=123,
                    process_start_time=None,
                    started_at=None,
                    log=None,
                    gate_dir=None,
                    head=None,
                    base_sha=None,
                    argv=None,
                )
            ),
        ),
        (
            {"local_suite_pid": "12"},
            _state(
                claim=GateClaim(
                    pid=None,
                    process_start_time=None,
                    started_at=None,
                    log=None,
                    gate_dir=None,
                    head=None,
                    base_sha=None,
                    argv=None,
                )
            ),
        ),
        (
            {"local_suite_pid": 3.5},
            _state(
                claim=GateClaim(
                    pid=None,
                    process_start_time=None,
                    started_at=None,
                    log=None,
                    gate_dir=None,
                    head=None,
                    base_sha=None,
                    argv=None,
                )
            ),
        ),
        (
            {"local_suite_pid": -1},
            _state(
                claim=GateClaim(
                    pid=None,
                    process_start_time=None,
                    started_at=None,
                    log=None,
                    gate_dir=None,
                    head=None,
                    base_sha=None,
                    argv=None,
                )
            ),
        ),
        (
            {"local_suite_pid": 123, "local_suite_argv": "python -c pass"},
            _state(
                claim=GateClaim(
                    pid=123,
                    process_start_time=None,
                    started_at=None,
                    log=None,
                    gate_dir=None,
                    head=None,
                    base_sha=None,
                    argv=None,
                )
            ),
        ),
    ],
    ids=[
        "empty",
        "legacy-pid-and-head",
        "none-in-every-field",
        "malformed-counters",
        "string-pid",
        "float-pid",
        "negative-pid",
        "string-argv",
    ],
)
def test_decode_gate_cases(record: dict[str, Any], expected: GateState) -> None:
    assert decode_gate(record) == expected


def test_claim_round_trip() -> None:
    claim = GateClaim(
        pid=123,
        process_start_time=456.0,
        started_at=datetime.now(UTC).isoformat(),
        log="suite.log",
        gate_dir="gate",
        head="abc123",
        base_sha="def456",
        argv=("python", "-c", "pass"),
    )
    counters = GateCounters(resync=2, orphan=1, infra=1)

    decoded = decode_gate(claim_updates(claim, counters))

    assert decoded.claim == claim
    assert decoded.counters == counters


def test_abort_streak_round_trip_pins_key_order_and_values() -> None:
    streak = AbortStreak(count=2, patch_id="abc123")

    updates = abort_streak_updates(streak)

    assert ABORT_STREAK_KEYS == ("local_gate_abort_streak", "local_gate_abort_streak_patch_id")
    assert list(updates) == list(ABORT_STREAK_KEYS)
    assert updates == {
        "local_gate_abort_streak": 2,
        "local_gate_abort_streak_patch_id": "abc123",
    }
    assert decode_gate(updates).abort_streak == streak


def test_default_bounds_equal_the_model_constants() -> None:
    assert DEFAULT_BOUNDS == GateBounds()
    assert DEFAULT_BOUNDS.max_resyncs == MAX_RESYNCS
    assert DEFAULT_BOUNDS.max_orphans == MAX_ORPHANS
    assert DEFAULT_BOUNDS.max_infra_relaunches == LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
    assert DEFAULT_BOUNDS.abort_streak_limit == ABORT_STREAK_LIMIT


@pytest.mark.parametrize(
    "field",
    ["max_resyncs", "max_orphans", "max_infra_relaunches", "abort_streak_limit"],
)
def test_gate_bounds_are_frozen(field: str) -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(DEFAULT_BOUNDS, field, 0)


def test_cleared_claim_never_names_a_counter() -> None:
    assert set(CLEARED_CLAIM) == set(CLAIM_KEYS)
    assert set(CLEARED_CLAIM).isdisjoint(COUNTER_KEYS)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (RelaunchReason.RESYNC, GateCounters(resync=3, orphan=1, infra=2)),
        (RelaunchReason.ORPHAN, GateCounters(resync=2, orphan=2, infra=2)),
        (RelaunchReason.INFRA, GateCounters(resync=2, orphan=1, infra=3)),
    ],
)
def test_bumped_moves_exactly_one_field(reason: RelaunchReason, expected: GateCounters) -> None:
    assert GateCounters(resync=2, orphan=1, infra=2).bumped(reason) == expected
    with pytest.raises(ValueError):
        GateCounters().bumped(RelaunchReason.NEW)


def test_model_keys_match_the_compatibility_names() -> None:
    import charlie_work.workflow  # noqa: F401  (import before orchestration.* submodules)
    from charlie_work.orchestration import local_gate_finalize, local_merge_gate

    assert CLAIM_KEYS == local_merge_gate.LOCAL_SUITE_CLAIM_FIELDS
    assert PASSED_KEYS == local_gate_finalize.LOCAL_SUITE_PASSED_FIELDS
    assert MAX_RESYNCS == local_merge_gate.LOCAL_SUITE_GATE_MAX_RESYNCS
    assert MAX_ORPHANS == local_merge_gate.LOCAL_SUITE_GATE_MAX_ORPHANS
    assert ABORT_STREAK_LIMIT == local_merge_gate.LOCAL_GATE_ABORT_STREAK_LIMIT
    assert (
        LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
        == local_merge_gate.LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
    )


def test_gate_keys_in_unescalate_reset_fields_are_model_keys() -> None:
    from charlie_work.unescalate_reset_fields import UNESCALATE_PR_RESET_FIELDS

    rework_owned = {
        "local_merge_conflict_rework_attempts",
        "local_suite_failed_rework_attempts",
        "local_merge_rework_reason",
    }
    local_keys = {
        key
        for key in UNESCALATE_PR_RESET_FIELDS
        if key.startswith(("local_suite_", "local_gate_", "local_merge_"))
    }

    assert local_keys - rework_owned == set(GATE_UNESCALATE_KEYS)


def test_launch_requires_counters() -> None:
    parameters = inspect.signature(OrchestratorApp._local_gate_launch).parameters

    counters = parameters["counters"]
    assert counters.kind is inspect.Parameter.KEYWORD_ONLY
    assert counters.default is inspect.Parameter.empty
    assert "resync_count" not in parameters
    assert "orphan_count" not in parameters
    assert "infra_relaunch_count" not in parameters
