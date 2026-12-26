from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from charlie_work.config import DispatchConfig
from charlie_work.instrumentation import log_event, query_events
from charlie_work.state import (
    arm_dispatch_stale_alert,
    backfill_dispatch_baseline,
    record_non_empty_dispatch,
)
from charlie_work.workflow import check_dispatch_staleness


def _iso_now(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _state_with_baseline(ts: str, issue_numbers: list[int]) -> dict[str, Any]:
    return record_non_empty_dispatch({}, ts, issue_numbers)


def _backlog(*, nonempty: bool, observed: bool = True) -> dict[str, object]:
    if not observed:
        return {"observed": False, "open_total": 0, "dispatchable": 0}
    return {"observed": True, "open_total": 1 if nonempty else 0, "dispatchable": 0}


def test_stale_when_last_nonempty_dispatch_exceeds_threshold() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 10))
    state = _state_with_baseline(old, [1, 2])

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["age_seconds"] == (threshold_minutes + 10) * 60
    assert result["threshold_seconds"] == threshold_minutes * 60
    assert result["last_dispatch_at"] == old
    assert result["last_dispatch_issue_numbers"] == [1, 2]
    assert result["backlog_observed"] is True
    assert result["backlog_open_total"] == 1


def test_not_stale_when_last_nonempty_dispatch_within_threshold() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    recent = _iso_now(now - timedelta(minutes=threshold_minutes - 10))
    state = _state_with_baseline(recent, [3])

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is False
    assert result["should_emit"] is False
    assert result["age_seconds"] == (threshold_minutes - 10) * 60
    assert result["last_dispatch_at"] == recent


def test_not_stale_when_no_baseline() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)

    result = check_dispatch_staleness({}, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is False
    assert result["last_dispatch_at"] is None
    assert result["reason"] == "no_baseline"


def test_most_recent_nonempty_dispatch_wins_past_empty_events() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])
    recent = _iso_now(now - timedelta(minutes=30))
    state = record_non_empty_dispatch(state, recent, [2])

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is False
    assert result["age_seconds"] == 30 * 60
    assert result["last_dispatch_at"] == recent


def test_not_stale_when_backlog_not_observed() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    result = check_dispatch_staleness(
        state,
        config,
        _backlog(nonempty=True, observed=False),
        now=now,
    )

    assert result["stale"] is False
    assert result["reason"] == "backlog_not_observed"


def test_not_stale_when_backlog_genuinely_empty() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    result = check_dispatch_staleness(
        state,
        config,
        _backlog(nonempty=False),
        now=now,
    )

    assert result["stale"] is False
    assert result["backlog_open_total"] == 0
    assert result["reason"] == "empty_backlog"


def test_zero_threshold_disables() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=0)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is False
    assert result["threshold_seconds"] == 0


def test_current_pass_dispatched_short_circuits() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    result = check_dispatch_staleness(
        state,
        config,
        _backlog(nonempty=True),
        now=now,
        recent_issue_numbers=[2],
    )

    assert result["stale"] is False
    assert result["age_seconds"] == 0
    assert result["last_dispatch_at"] == _iso_now(now)


def test_dispatch_stale_event_classified_as_warning(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    log_event(state_path, "dispatch_stale", {"age_seconds": 123})

    events = query_events(state_path, kind="dispatch_stale")

    assert len(events) == 1
    assert events[0]["level"] == "warning"


def _backlog_blocked(*, open_total: int = 2, blocked: int = 2) -> dict[str, object]:
    return {
        "observed": True,
        "open_total": open_total,
        "dispatchable": 0,
        "blocked_by_open_dependency": blocked,
    }


def test_not_stale_when_all_ready_issues_blocked_by_dependencies() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    result = check_dispatch_staleness(
        state,
        config,
        _backlog_blocked(open_total=2, blocked=2),
        now=now,
    )

    assert result["stale"] is False
    assert result["reason"] == "all_ready_blocked_by_dependencies"
    assert result["backlog_dispatchable"] == 0
    assert result["backlog_blocked_by_open_dependency"] == 2


def test_still_stale_when_no_ready_issues_at_all() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    backlog = {
        "observed": True,
        "open_total": 87,
        "dispatchable": 0,
        "blocked_by_open_dependency": 0,
        "missing_ready": 87,
    }
    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is True
    assert result["reason"] == "dispatch_stale"
    assert result["backlog_dispatchable"] == 0
    assert result["backlog_blocked_by_open_dependency"] == 0


def test_stale_when_dispatchable_issues_exist_despite_some_blocked() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    old = _iso_now(now - timedelta(minutes=90))
    state = _state_with_baseline(old, [1])

    backlog = {
        "observed": True,
        "open_total": 3,
        "dispatchable": 1,
        "blocked_by_open_dependency": 2,
    }
    result = check_dispatch_staleness(state, config, backlog, now=now)

    assert result["stale"] is True
    assert result["reason"] == "dispatch_stale"


def test_stale_survives_far_more_passes_than_the_old_100_row_lookback(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 240
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 60))
    state = _state_with_baseline(old, [1761])

    result: dict[str, Any] = {}
    for _ in range(145):
        log_event(state_path, "dispatch", {"issue_numbers": []})
        result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)
        assert result["stale"] is True, result
        assert result["reason"] == "dispatch_stale"
        assert result["last_dispatch_at"] == old

    assert result["age_seconds"] == (threshold_minutes + 60) * 60
    assert len(query_events(state_path, kind="dispatch")) == 145


def test_should_emit_true_on_first_stale_detection() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 10))
    state = _state_with_baseline(old, [1])

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["should_emit"] is True


def test_should_emit_false_while_within_reminder_window() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 10))
    state = _state_with_baseline(old, [1])
    state = arm_dispatch_stale_alert(
        state, _iso_now(now - timedelta(minutes=threshold_minutes - 1))
    )

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["should_emit"] is False


def test_should_emit_true_again_once_reminder_interval_elapses() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 300
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes * 3))
    state = _state_with_baseline(old, [1])
    state = arm_dispatch_stale_alert(
        state, _iso_now(now - timedelta(minutes=threshold_minutes + 1))
    )

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["should_emit"] is True


def test_should_emit_stays_false_across_many_passes_within_reminder_window() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes * 5))
    state = _state_with_baseline(old, [1])
    state = arm_dispatch_stale_alert(state, _iso_now(now))

    emit_count = 0
    for _ in range(50):
        result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)
        assert result["stale"] is True
        if result["should_emit"]:
            emit_count += 1

    assert emit_count == 0


def test_should_emit_false_when_not_stale() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    recent = _iso_now(now - timedelta(minutes=threshold_minutes - 5))
    state = _state_with_baseline(recent, [1])
    state = arm_dispatch_stale_alert(
        state, _iso_now(now - timedelta(minutes=threshold_minutes * 10))
    )

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is False
    assert result["should_emit"] is False


def test_should_emit_false_within_reminder_floor_despite_short_threshold() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 15
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 5))
    state = _state_with_baseline(old, [1])
    state = arm_dispatch_stale_alert(state, _iso_now(now - timedelta(minutes=20)))

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["should_emit"] is False


def test_should_emit_true_once_the_reminder_floor_itself_elapses() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 15
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 300))
    state = _state_with_baseline(old, [1])
    state = arm_dispatch_stale_alert(state, _iso_now(now - timedelta(minutes=241)))

    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["should_emit"] is True


def test_backfilled_baseline_reports_stale_not_no_baseline(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    now = datetime.now(UTC).replace(microsecond=0)
    threshold_minutes = 60
    config = DispatchConfig(dispatch_staleness_minutes=threshold_minutes)
    old = _iso_now(now - timedelta(minutes=threshold_minutes + 30))
    log_event(state_path, "dispatch", {"issue_numbers": [1761]})
    import sqlite3

    conn = sqlite3.connect(state_path.parent / "events.db")
    conn.execute("UPDATE events SET ts = ? WHERE kind = 'dispatch'", (old,))
    conn.commit()
    conn.close()

    state: dict[str, Any] = {}
    assert "dispatch_cadence" not in state

    state = backfill_dispatch_baseline(state, state_path)
    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is True
    assert result["reason"] == "dispatch_stale"
    assert result["last_dispatch_at"] == old


def test_no_backfill_candidate_still_reports_no_baseline(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    now = datetime.now(UTC).replace(microsecond=0)
    config = DispatchConfig(dispatch_staleness_minutes=60)
    log_event(state_path, "dispatch", {"issue_numbers": []})

    state = backfill_dispatch_baseline({}, state_path)
    result = check_dispatch_staleness(state, config, _backlog(nonempty=True), now=now)

    assert result["stale"] is False
    assert result["reason"] == "no_baseline"
