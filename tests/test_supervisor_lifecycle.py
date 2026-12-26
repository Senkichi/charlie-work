from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from charlie_work.instrumentation import close_db, log_event, query_events
from charlie_work.supervisor_lifecycle import (
    FLEET_PASS_COMPLETED,
    HEARTBEAT_FILENAME,
    SUPERVISOR_EXITED,
    SUPERVISOR_STARTED,
    SUPERVISOR_WEDGE_LOOP,
    detect_prior_abnormal_exit,
    detect_wedge_kill_loop,
    is_exit_alertable,
    record_fleet_pass_completed,
    record_prior_abnormal_exit,
    record_supervisor_exit,
    record_supervisor_started,
    record_wedge_kill_loop,
    supervisor_heartbeat_path,
    update_supervisor_heartbeat,
)
from charlie_work.wedge_watchdog import WEDGE_KILL_EVENT_KIND


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


_started = datetime.now(UTC).replace(microsecond=0)
STARTED_AT = _iso(_started)
BEAT_AT = _iso(_started + timedelta(seconds=2609))


@pytest.fixture(autouse=True)
def _close_db_after_test(tmp_path: Path) -> None:
    yield
    close_db(supervisor_heartbeat_path(str(tmp_path / "fleet")))


def _heartbeat_file(fleet_dir: Path) -> Path:
    return fleet_dir / HEARTBEAT_FILENAME


def test_supervisor_heartbeat_path_respects_override(tmp_path: Path) -> None:
    assert (
        supervisor_heartbeat_path(str(tmp_path / "fleet"))
        == tmp_path / "fleet" / HEARTBEAT_FILENAME
    )


def test_record_supervisor_started_writes_heartbeat_and_event(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir,
        pid=12345,
        started_at=STARTED_AT,
        full_pass_interval_seconds=300,
        max_pass_runtime_seconds=300,
    )

    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["pid"] == 12345
    assert hb["started_at"] == STARTED_AT
    assert hb["last_beat_at"] == STARTED_AT
    assert hb["pass_number"] == 0
    assert hb["full_pass_interval_seconds"] == 300
    assert hb["max_pass_runtime_seconds"] == 300
    assert hb["exited_at"] is None
    assert hb["exit_code"] is None

    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_STARTED)
    assert len(events) == 1
    assert events[0]["payload"]["pid"] == 12345
    assert events[0]["payload"]["full_pass_interval_seconds"] == 300
    assert events[0]["payload"]["max_pass_runtime_seconds"] == 300
    assert events[0]["repo"] == "fleet"


def test_update_supervisor_heartbeat_preserves_started_and_updates_beat(
    tmp_path: Path,
) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=99, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    update_supervisor_heartbeat(fleet_dir, pass_number=4, last_beat_at=BEAT_AT)

    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["started_at"] == STARTED_AT
    assert hb["pid"] == 99
    assert hb["last_beat_at"] == BEAT_AT
    assert hb["pass_number"] == 4
    assert hb["exited_at"] is None


def test_update_supervisor_heartbeat_skips_write_when_file_corrupt(
    tmp_path: Path,
    caplog: Any,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    heartbeat_path = _heartbeat_file(fleet_dir)
    heartbeat_path.write_text("{not json", encoding="utf-8")

    with caplog.at_level("WARNING", logger="charlie_work.supervisor_lifecycle"):
        update_supervisor_heartbeat(str(fleet_dir), pass_number=4, last_beat_at=BEAT_AT)

    assert heartbeat_path.read_text(encoding="utf-8") == "{not json"
    assert "unreadable" in caplog.text
    assert "JSONDecodeError" in caplog.text


def test_heartbeat_read_for_merge_warns_with_cause_when_not_an_object(
    tmp_path: Path,
    caplog: Any,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    heartbeat_path = _heartbeat_file(fleet_dir)
    heartbeat_path.write_text("[]", encoding="utf-8")

    with caplog.at_level("WARNING", logger="charlie_work.supervisor_lifecycle"):
        update_supervisor_heartbeat(str(fleet_dir), pass_number=4, last_beat_at=BEAT_AT)

    assert heartbeat_path.read_text(encoding="utf-8") == "[]"
    assert "not a JSON object" in caplog.text
    assert "list" in caplog.text


def test_update_supervisor_heartbeat_starts_fresh_when_file_missing(
    tmp_path: Path,
) -> None:
    fleet_dir = str(tmp_path / "fleet")
    update_supervisor_heartbeat(fleet_dir, pass_number=0, last_beat_at=BEAT_AT)

    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["last_beat_at"] == BEAT_AT
    assert hb["pass_number"] == 0


def test_record_supervisor_exit_skips_stamp_when_heartbeat_corrupt(
    tmp_path: Path,
    caplog: Any,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    heartbeat_path = _heartbeat_file(fleet_dir)
    heartbeat_path.write_text("{not json", encoding="utf-8")

    with caplog.at_level("WARNING", logger="charlie_work.supervisor_lifecycle"):
        payload = record_supervisor_exit(
            str(fleet_dir), exit_code=0, passes=1, started_at=STARTED_AT, reason="completed"
        )

    assert payload["exit_code"] == 0
    assert heartbeat_path.read_text(encoding="utf-8") == "{not json"
    assert "unreadable" in caplog.text


def test_reader_tolerates_a_preexisting_partial_record(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    heartbeat_path = _heartbeat_file(fleet_dir)
    heartbeat_path.write_text(
        json.dumps({"last_beat_at": BEAT_AT, "pass_number": 4}), encoding="utf-8"
    )

    prior = detect_prior_abnormal_exit(str(fleet_dir))
    assert prior is not None
    assert prior["prior_pid"] is None
    assert prior["prior_started_at"] is None
    assert prior["prior_last_beat_at"] == BEAT_AT
    assert prior["prior_pass_number"] == 4
    assert prior["uptime_seconds"] is None


def test_detect_prior_abnormal_exit_none_when_no_heartbeat(tmp_path: Path) -> None:
    assert detect_prior_abnormal_exit(str(tmp_path / "fleet")) is None


def test_detect_prior_abnormal_exit_none_when_clean_exit_recorded(
    tmp_path: Path,
) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=1, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    record_supervisor_exit(
        fleet_dir, exit_code=0, passes=3, started_at=STARTED_AT, reason="completed"
    )
    assert detect_prior_abnormal_exit(fleet_dir) is None


def test_detect_prior_abnormal_exit_returns_payload_when_killed(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=4242, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    update_supervisor_heartbeat(fleet_dir, pass_number=9, last_beat_at=BEAT_AT)

    prior = detect_prior_abnormal_exit(fleet_dir)
    assert prior is not None
    assert prior["prior_pid"] == 4242
    assert prior["prior_started_at"] == STARTED_AT
    assert prior["prior_last_beat_at"] == BEAT_AT
    assert prior["prior_pass_number"] == 9
    assert prior["uptime_seconds"] is not None
    assert prior["uptime_seconds"] == pytest.approx(2609.0, abs=1.0)


def test_detect_prior_abnormal_exit_none_when_heartbeat_corrupt(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    _heartbeat_file(fleet_dir).write_text("{not json", encoding="utf-8")
    assert detect_prior_abnormal_exit(str(fleet_dir)) is None


def test_record_prior_abnormal_exit_emits_alertable_event(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    prior = {
        "prior_pid": 4242,
        "prior_started_at": STARTED_AT,
        "prior_last_beat_at": BEAT_AT,
        "prior_pass_number": 9,
        "uptime_seconds": 2609.0,
    }
    payload = record_prior_abnormal_exit(fleet_dir, prior)

    assert payload["exit_code"] is None
    assert payload["reason"] == "prior_supervisor_terminated_without_exit_event"
    assert payload["passes"] == 9
    assert payload["prior_pid"] == 4242

    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_EXITED)
    assert len(events) == 1
    assert events[0]["payload"]["exit_code"] is None
    assert events[0]["repo"] == "fleet"


def test_record_supervisor_exit_stamps_heartbeat_and_emits_event(
    tmp_path: Path,
) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=7, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    payload = record_supervisor_exit(
        fleet_dir, exit_code=0, passes=5, started_at=STARTED_AT, reason="completed"
    )

    assert payload["exit_code"] == 0
    assert payload["passes"] == 5
    assert payload["reason"] == "completed"
    assert payload["uptime_seconds"] is not None

    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["exited_at"] is not None
    assert hb["exit_code"] == 0

    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_EXITED)
    assert len(events) == 1
    assert events[0]["payload"]["exit_code"] == 0


def test_record_supervisor_exit_nonzero_exit_code(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=7, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    record_supervisor_exit(
        fleet_dir, exit_code=1, passes=2, started_at=STARTED_AT, reason="exception"
    )
    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["exit_code"] == 1
    assert hb["exited_at"] is not None


def test_is_exit_alertable_policy() -> None:
    assert is_exit_alertable(0) is False
    assert is_exit_alertable(1) is True
    assert is_exit_alertable(-1) is True
    assert is_exit_alertable(None) is True


def test_full_lifecycle_started_then_clean_exit_then_new_start_detects_no_gap(
    tmp_path: Path,
) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=1, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    update_supervisor_heartbeat(fleet_dir, pass_number=3, last_beat_at=BEAT_AT)
    record_supervisor_exit(
        fleet_dir, exit_code=0, passes=3, started_at=STARTED_AT, reason="completed"
    )

    assert detect_prior_abnormal_exit(fleet_dir) is None


def test_full_lifecycle_killed_then_new_start_detects_gap(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir, pid=1, started_at=STARTED_AT, full_pass_interval_seconds=300
    )
    update_supervisor_heartbeat(fleet_dir, pass_number=9, last_beat_at=BEAT_AT)

    prior = detect_prior_abnormal_exit(fleet_dir)
    assert prior is not None
    record_prior_abnormal_exit(fleet_dir, prior)

    exited = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_EXITED)
    assert len(exited) == 1
    assert exited[0]["payload"]["exit_code"] is None
    assert exited[0]["payload"]["reason"] == "prior_supervisor_terminated_without_exit_event"


def test_record_supervisor_started_swallows_heartbeat_write_failure(
    tmp_path: Path,
    monkeypatch: Any,
    caplog: Any,
) -> None:
    fleet_dir = str(tmp_path / "fleet")

    def failing_write(_path: Path, _payload: dict[str, Any]) -> None:
        raise OSError("heartbeat disk full")

    monkeypatch.setattr(
        "charlie_work.supervisor_lifecycle._write_heartbeat",
        failing_write,
    )

    with caplog.at_level("WARNING", logger="charlie_work.supervisor_lifecycle"):
        record_supervisor_started(
            fleet_dir,
            pid=12345,
            started_at=STARTED_AT,
            full_pass_interval_seconds=300,
        )

    assert "heartbeat disk full" in caplog.text
    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_STARTED)
    assert len(events) == 1
    assert events[0]["payload"]["pid"] == 12345


def test_record_supervisor_started_swallows_event_log_failure(
    tmp_path: Path,
    monkeypatch: Any,
    caplog: Any,
) -> None:
    fleet_dir = str(tmp_path / "fleet")

    def failing_log(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("event db full")

    monkeypatch.setattr(
        "charlie_work.supervisor_lifecycle.log_event",
        failing_log,
    )

    with caplog.at_level("WARNING", logger="charlie_work.supervisor_lifecycle"):
        record_supervisor_started(
            fleet_dir,
            pid=12345,
            started_at=STARTED_AT,
            full_pass_interval_seconds=300,
        )

    assert "event db full" in caplog.text
    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["pid"] == 12345


def test_record_supervisor_started_stamps_wedge_kill_loop_alarm(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir,
        pid=12345,
        started_at=STARTED_AT,
        full_pass_interval_seconds=300,
        wedge_kill_loop_alarm=5,
    )
    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["wedge_kill_loop_alarm"] == 5
    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_STARTED)
    assert events[0]["payload"]["wedge_kill_loop_alarm"] == 5


def test_record_supervisor_started_stamps_orchestrator_root(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_supervisor_started(
        fleet_dir,
        pid=12345,
        started_at=STARTED_AT,
        full_pass_interval_seconds=300,
        orchestrator_root="C:/srv/charlie-work-daemon",
    )
    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["orchestrator_root"] == "C:/srv/charlie-work-daemon"
    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_STARTED)
    assert events[0]["payload"]["orchestrator_root"] == "C:/srv/charlie-work-daemon"


def test_update_supervisor_heartbeat_restamps_orchestrator_root(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    update_supervisor_heartbeat(
        fleet_dir,
        pass_number=4,
        last_beat_at=BEAT_AT,
        orchestrator_root="C:/srv/charlie-work-daemon",
    )
    update_supervisor_heartbeat(fleet_dir, pass_number=5, last_beat_at=BEAT_AT)
    hb = json.loads(_heartbeat_file(tmp_path / "fleet").read_text(encoding="utf-8"))
    assert hb["orchestrator_root"] == "C:/srv/charlie-work-daemon"
    assert hb["pass_number"] == 5


def test_record_fleet_pass_completed_writes_event(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    record_fleet_pass_completed(fleet_dir, pass_number=3, outcome="ok")
    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=FLEET_PASS_COMPLETED)
    assert len(events) == 1
    assert events[0]["payload"] == {"pass_number": 3, "outcome": "ok"}


def test_detect_wedge_kill_loop_disabled_at_zero_threshold(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    path = supervisor_heartbeat_path(fleet_dir)
    for _ in range(5):
        log_event(path, WEDGE_KILL_EVENT_KIND, {}, repo="fleet")
    assert detect_wedge_kill_loop(fleet_dir, threshold=0) is None


def test_detect_wedge_kill_loop_no_events_returns_none(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    assert detect_wedge_kill_loop(fleet_dir, threshold=3) is None


def test_detect_wedge_kill_loop_fires_exactly_at_threshold(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    path = supervisor_heartbeat_path(fleet_dir)
    for _ in range(3):
        log_event(path, WEDGE_KILL_EVENT_KIND, {"reason": "stale_beat"}, repo="fleet")

    detection = detect_wedge_kill_loop(fleet_dir, threshold=3)
    assert detection is not None
    assert detection["count"] == 3
    assert detection["threshold"] == 3
    assert detection["since_pass_completed_at"] is None


def test_detect_wedge_kill_loop_does_not_refire_past_threshold(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    path = supervisor_heartbeat_path(fleet_dir)
    for _ in range(4):
        log_event(path, WEDGE_KILL_EVENT_KIND, {}, repo="fleet")

    assert detect_wedge_kill_loop(fleet_dir, threshold=3) is None


def test_detect_wedge_kill_loop_resets_after_completed_pass(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    path = supervisor_heartbeat_path(fleet_dir)
    log_event(path, WEDGE_KILL_EVENT_KIND, {}, repo="fleet")
    log_event(path, WEDGE_KILL_EVENT_KIND, {}, repo="fleet")
    log_event(path, FLEET_PASS_COMPLETED, {"pass_number": 1, "outcome": "ok"}, repo="fleet")
    log_event(path, WEDGE_KILL_EVENT_KIND, {}, repo="fleet")
    log_event(path, WEDGE_KILL_EVENT_KIND, {}, repo="fleet")

    assert detect_wedge_kill_loop(fleet_dir, threshold=4) is None
    detection = detect_wedge_kill_loop(fleet_dir, threshold=2)
    assert detection is not None
    assert detection["count"] == 2
    assert detection["since_pass_completed_at"] is not None


def test_record_wedge_kill_loop_writes_event(tmp_path: Path) -> None:
    fleet_dir = str(tmp_path / "fleet")
    detection = {
        "count": 3,
        "threshold": 3,
        "since_pass_completed_at": None,
        "first_kill_at": "2026-01-01T00:00:00Z",
        "last_kill_at": "2026-01-01T00:10:00Z",
    }
    payload = record_wedge_kill_loop(fleet_dir, detection)
    assert payload == detection
    events = query_events(supervisor_heartbeat_path(fleet_dir), kind=SUPERVISOR_WEDGE_LOOP)
    assert len(events) == 1
    assert events[0]["payload"]["count"] == 3
    assert events[0]["level"] == "error"
