from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from charlie_work.ci_headroom import (
    ALLOCATION_EVENT_KIND,
    ci_headroom_available,
)
from charlie_work.instrumentation import log_event, query_events


def _log_allocation(
    state_path: Path,
    targets: list[dict[str, Any]],
    *,
    budget: int = 8,
) -> None:
    log_event(
        state_path,
        ALLOCATION_EVENT_KIND,
        {
            "budget": budget,
            "budget_reason": "test",
            "targets": targets,
            "changes": [],
            "notes": [],
        },
    )


def _target(
    repo: str,
    *,
    capacity: int,
    demand: int,
    running: int | None = None,
    target: int | None = None,
    pinned: bool = False,
) -> dict[str, Any]:
    return {
        "repo": repo,
        "capacity": capacity,
        "demand": demand,
        "running": running if running is not None else min(capacity, demand),
        "target": target if target is not None else min(capacity, demand),
        "pinned": pinned,
    }


def _unavailable_events(state_path: Path) -> list[dict[str, Any]]:
    return query_events(state_path, kind="ci_headroom_unavailable")


def test_headroom_available_computes_from_freshest_target(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=3)])

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result == 4
    assert _unavailable_events(state_path) == []


def test_headroom_ratio_floors_a_fractional_ceiling(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/swole", capacity=2, demand=0)])

    result = ci_headroom_available(
        "Senkichi/swole", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result == 3


def test_headroom_saturated_clamps_to_zero_not_negative(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=18)])

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result == 0
    assert _unavailable_events(state_path) == []


def test_headroom_selects_the_matching_repo_among_several_targets(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(
        state_path,
        [
            _target("Senkichi/swole", capacity=2, demand=2),
            _target("Senkichi/job-cannon", capacity=5, demand=1),
            _target("Senkichi/fresh-eyes", capacity=1, demand=0),
        ],
    )

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.0, fleet_state_path=state_path
    )

    assert result == 4


def test_headroom_uses_the_freshest_event_when_several_exist(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=1)])
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=4)])

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.0, fleet_state_path=state_path
    )

    assert result == 1


def test_headroom_none_and_logged_when_no_allocation_event_exists(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    events = _unavailable_events(state_path)
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "no_data"
    assert events[0]["repo"] == "Senkichi/job-cannon"
    assert events[0]["level"] == "warning"


def test_headroom_none_and_logged_when_event_is_stale(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=1)])

    future = datetime.now(UTC) + timedelta(minutes=40)
    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path, now=future
    )

    assert result is None
    events = _unavailable_events(state_path)
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "stale"


def test_headroom_not_stale_within_the_max_data_age_window(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=1)])

    just_inside_window = datetime.now(UTC) + timedelta(minutes=20)
    result = ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.5,
        fleet_state_path=state_path,
        now=just_inside_window,
    )

    assert result == 6
    assert _unavailable_events(state_path) == []


def test_headroom_respects_custom_max_data_age_minutes(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=1)])

    ten_minutes_later = datetime.now(UTC) + timedelta(minutes=10)
    result = ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.5,
        fleet_state_path=state_path,
        max_data_age_minutes=5,
        now=ten_minutes_later,
    )

    assert result is None
    assert _unavailable_events(state_path)[0]["payload"]["reason"] == "stale"


def test_headroom_none_and_logged_for_unconfigured_repo(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/swole", capacity=2, demand=1)])

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    events = _unavailable_events(state_path)
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "unconfigured"


def test_headroom_none_and_logged_when_demand_is_pinned(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(
        state_path,
        [_target("Senkichi/job-cannon", capacity=5, demand=0, pinned=True)],
    )

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    events = _unavailable_events(state_path)
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "pinned"


def test_headroom_none_and_logged_when_targets_is_not_a_list(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    log_event(state_path, ALLOCATION_EVENT_KIND, {"targets": "not-a-list"})

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    assert _unavailable_events(state_path)[0]["payload"]["reason"] == "unconfigured"


def test_headroom_none_and_logged_when_event_payload_is_null_in_db(tmp_path: Path) -> None:
    import sqlite3

    state_path = tmp_path / "state.json"
    db_path = state_path.parent / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, kind TEXT, payload TEXT,
            repo TEXT, correlation_id TEXT, pr_number INTEGER,
            issue_number INTEGER, level TEXT DEFAULT 'info'
        );
        """
    )
    conn.execute(
        "INSERT INTO events (ts, kind, payload) VALUES (?, ?, NULL)",
        (datetime.now(UTC).isoformat(), ALLOCATION_EVENT_KIND),
    )
    conn.commit()
    conn.close()

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    events = _unavailable_events(state_path)
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "unconfigured"


def test_headroom_none_and_logged_for_non_integer_capacity_or_demand(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(
        state_path,
        [{"repo": "Senkichi/job-cannon", "capacity": "5", "demand": 1, "pinned": False}],
    )

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    assert _unavailable_events(state_path)[0]["payload"]["reason"] == "malformed"


def test_headroom_none_when_capacity_or_demand_is_a_bool(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(
        state_path,
        [{"repo": "Senkichi/job-cannon", "capacity": 5, "demand": True, "pinned": False}],
    )

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None
    assert _unavailable_events(state_path)[0]["payload"]["reason"] == "malformed"


def test_headroom_none_and_logged_when_no_events_db_directory_exists(tmp_path: Path) -> None:
    state_path = tmp_path / "does-not-exist" / "state.json"

    result = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path
    )

    assert result is None


def test_min_in_flight_demand_floors_a_stale_low_reading(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=0)])

    result = ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.0,
        fleet_state_path=state_path,
        min_in_flight_demand=3,
    )

    assert result == 2


def test_min_in_flight_demand_below_measured_demand_is_a_no_op(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _log_allocation(state_path, [_target("Senkichi/job-cannon", capacity=5, demand=4)])

    result = ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.0,
        fleet_state_path=state_path,
        min_in_flight_demand=1,
    )

    assert result == 1


def test_diagnostic_state_path_and_repo_override_where_the_event_lands(tmp_path: Path) -> None:
    fleet_state_path = tmp_path / "fleet" / "state.json"
    per_repo_state_path = tmp_path / "per-repo" / "state.json"

    result = ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.5,
        fleet_state_path=fleet_state_path,
        diagnostic_state_path=per_repo_state_path,
        diagnostic_repo="job-cannon",
    )

    assert result is None
    assert _unavailable_events(fleet_state_path) == []
    per_repo_events = query_events(per_repo_state_path, kind="ci_headroom_unavailable")
    assert len(per_repo_events) == 1
    assert per_repo_events[0]["repo"] == "job-cannon"
    assert per_repo_events[0]["payload"]["reason"] == "no_data"


def test_unavailable_event_not_repeated_for_same_reason_within_the_window(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    t0 = datetime.now(UTC)

    ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path, now=t0
    )
    ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.5,
        fleet_state_path=state_path,
        now=t0 + timedelta(minutes=5),
    )

    events = _unavailable_events(state_path)
    assert len(events) == 1


def test_unavailable_event_repeats_once_the_interval_elapses(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    t0 = datetime.now(UTC)

    ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path, now=t0
    )
    ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.5,
        fleet_state_path=state_path,
        now=t0 + timedelta(minutes=31),
    )

    events = _unavailable_events(state_path)
    assert len(events) == 2


def test_unavailable_event_repeats_immediately_on_a_reason_transition(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    t0 = datetime.now(UTC)

    first = ci_headroom_available(
        "Senkichi/job-cannon", headroom_ratio=1.5, fleet_state_path=state_path, now=t0
    )
    assert first is None

    _log_allocation(state_path, [_target("Senkichi/swole", capacity=2, demand=1)])
    second = ci_headroom_available(
        "Senkichi/job-cannon",
        headroom_ratio=1.5,
        fleet_state_path=state_path,
        now=t0 + timedelta(minutes=1),
    )
    assert second is None

    events = _unavailable_events(state_path)
    assert len(events) == 2
    assert events[0]["payload"]["reason"] == "no_data"
    assert events[1]["payload"]["reason"] == "unconfigured"
