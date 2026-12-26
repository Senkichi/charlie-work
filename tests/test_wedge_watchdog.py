from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

from charlie_work.fleet_dispatch import (
    _spawn_supervise_child,
    run_fleet_supervise_loop,
)
from charlie_work.wedge_watchdog import (
    WEDGE_KILL_DEFAULT_PASS_TIMEOUT_SECONDS,
    WEDGE_KILL_EVENT_KIND,
    WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS,
    WEDGE_KILL_STALE_MULTIPLIER,
    WEDGE_REASON_BEAT_STALE,
    WEDGE_REASON_NO_FRESH_BEAT,
    WEDGE_REASON_NO_HEARTBEAT,
    WedgeWatchdog,
)


class FakeProcess:
    def __init__(
        self,
        poll_results: list[int | None] | None = None,
        *,
        block_until_killed: bool = False,
        pid: int = 12345,
        kill_raises: bool = False,
    ) -> None:
        self._poll_results = list(poll_results) if poll_results else [None]
        self.killed = False
        self.kill_count = 0
        self._wait_return: int = 0
        self._block_until_killed = block_until_killed
        self._killed_event = threading.Event()
        self.pid = pid
        self._kill_raises = kill_raises

    def wait(self) -> int:
        if self._block_until_killed:
            self._killed_event.wait(timeout=10.0)
        return self._wait_return

    def poll(self) -> int | None:
        if self._poll_results:
            return self._poll_results.pop(0)
        return 0

    def kill(self) -> None:
        if self._kill_raises:
            raise OSError("simulated kill failure")
        self.killed = True
        self.kill_count += 1
        self._killed_event.set()
        if not self._poll_results or self._poll_results[-1] is None:
            self._poll_results.append(1)


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _make_clock(start: datetime, late: datetime) -> Callable[[], datetime]:
    state = {"first": True}

    def _clock() -> datetime:
        if state["first"]:
            state["first"] = False
            return start
        return late

    return _clock


def _write_heartbeat(
    path: Path,
    *,
    last_beat_at: str | None,
    max_pass_runtime_seconds: int | None = 300,
    full_pass_interval_seconds: int | None = 300,
    exited_at: str | None = None,
    pid: int = 12345,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "pid": pid,
        "started_at": last_beat_at,
        "last_beat_at": last_beat_at,
        "pass_number": 1,
        "exited_at": exited_at,
        "exit_code": None,
    }
    if max_pass_runtime_seconds is not None:
        payload["max_pass_runtime_seconds"] = max_pass_runtime_seconds
    if full_pass_interval_seconds is not None:
        payload["full_pass_interval_seconds"] = full_pass_interval_seconds
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def test_is_wedged_true_when_heartbeat_stale(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1000)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is True
    assert heartbeat is not None
    assert heartbeat["pid"] == 12345
    assert reason == WEDGE_REASON_BEAT_STALE


def test_is_wedged_false_when_heartbeat_fresh(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=60)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, _heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert reason is None


def test_is_wedged_false_when_no_heartbeat(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=lambda: now,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert heartbeat is None
    assert reason is None


def test_is_wedged_false_when_supervisor_recorded_clean_exit(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=99999)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
        exited_at=_iso(start),
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, _heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert reason is None


def test_is_wedged_unparseable_last_beat_is_residue(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at="not-a-timestamp",
        max_pass_runtime_seconds=300,
    )

    within_grace_late = start + timedelta(seconds=1)
    process_a = FakeProcess()
    wd_a = WedgeWatchdog(
        process_a,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, within_grace_late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged_a, heartbeat_a, reason_a = wd_a._is_wedged()
    assert wedged_a is False
    assert heartbeat_a is not None
    assert reason_a is None

    after_grace_late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 1)
    process_b = FakeProcess()
    wd_b = WedgeWatchdog(
        process_b,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, after_grace_late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged_b, heartbeat_b, reason_b = wd_b._is_wedged()
    assert wedged_b is True
    assert heartbeat_b is not None
    assert reason_b == WEDGE_REASON_NO_FRESH_BEAT


def test_derive_pass_timeout_uses_max_pass_runtime_seconds(tmp_path: Path) -> None:
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(datetime.now(UTC)),
        max_pass_runtime_seconds=1800,
        full_pass_interval_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    heartbeat = json.loads(hb_path.read_text(encoding="utf-8"))
    assert wd._derive_pass_timeout(heartbeat) == 1800


def test_derive_pass_timeout_falls_back_to_full_pass_interval(tmp_path: Path) -> None:
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(datetime.now(UTC)),
        max_pass_runtime_seconds=None,
        full_pass_interval_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    heartbeat = json.loads(hb_path.read_text(encoding="utf-8"))
    assert wd._derive_pass_timeout(heartbeat) == 300


def test_derive_pass_timeout_falls_back_to_default(tmp_path: Path) -> None:
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(datetime.now(UTC)),
        max_pass_runtime_seconds=None,
        full_pass_interval_seconds=None,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    heartbeat = json.loads(hb_path.read_text(encoding="utf-8"))
    assert wd._derive_pass_timeout(heartbeat) == WEDGE_KILL_DEFAULT_PASS_TIMEOUT_SECONDS


def test_threshold_does_not_false_kill_on_a_healthy_long_pass(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1800)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=1800,
        full_pass_interval_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, _heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert reason is None


def test_is_wedged_false_when_residue_heartbeat_within_grace(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    near_grace_end = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS - 1)
    residue_beat = _iso(start - timedelta(seconds=9999))
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=residue_beat,
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, near_grace_end),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert heartbeat is not None
    assert heartbeat["last_beat_at"] == residue_beat
    assert reason is None


def test_is_wedged_false_when_residue_heartbeat_has_clean_exit_within_grace(
    tmp_path: Path,
) -> None:
    start = datetime.now(UTC)
    near_grace_end = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS - 1)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start - timedelta(seconds=9999)),
        max_pass_runtime_seconds=300,
        exited_at=_iso(start),
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, near_grace_end),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, _heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert reason is None


def test_is_wedged_true_when_residue_heartbeat_after_grace(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 1)
    residue_beat = _iso(start - timedelta(seconds=9999))
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=residue_beat,
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is True
    assert heartbeat is not None
    assert heartbeat["last_beat_at"] == residue_beat
    assert reason == WEDGE_REASON_NO_FRESH_BEAT


def test_residue_heartbeat_with_exited_at_after_grace_is_wedged_not_suppressed(
    tmp_path: Path,
) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 1)
    residue_beat = _iso(start - timedelta(seconds=9999))
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=residue_beat,
        max_pass_runtime_seconds=300,
        exited_at=_iso(start),
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is True
    assert heartbeat is not None
    assert heartbeat["last_beat_at"] == residue_beat
    assert reason == WEDGE_REASON_NO_FRESH_BEAT


def test_is_wedged_true_when_no_heartbeat_after_grace(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 1)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is True
    assert heartbeat is None
    assert reason == WEDGE_REASON_NO_HEARTBEAT


def test_is_wedged_same_second_beat_counts_as_own_not_residue(tmp_path: Path) -> None:
    start = datetime(2026, 1, 1, 12, 0, 0, 400000, tzinfo=UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 50)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess()
    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    wedged, heartbeat, reason = wd._is_wedged()
    assert wedged is False
    assert heartbeat is not None
    assert reason is None


def test_kill_message_for_no_heartbeat_reason_names_grace_not_threshold(
    tmp_path: Path,
) -> None:
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess(pid=22222)
    log_messages: list[str] = []
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    result = wd._kill(None, WEDGE_REASON_NO_HEARTBEAT)

    assert result is True
    assert len(log_messages) == 1
    message = log_messages[0]
    assert "no heartbeat file appeared" in message
    assert f"wedged [{WEDGE_REASON_NO_HEARTBEAT}]" in message
    assert "exceeds threshold" not in message
    assert len(event_calls) == 1
    _path, _kind, payload, _kwargs = event_calls[0]
    assert payload["reason"] == WEDGE_REASON_NO_HEARTBEAT


def test_kill_message_for_no_fresh_beat_reason_names_residue_not_threshold(
    tmp_path: Path,
) -> None:
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess(pid=22222)
    log_messages: list[str] = []
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    heartbeat = {"pid": 11111, "last_beat_at": "2020-01-01T00:00:00Z"}
    result = wd._kill(heartbeat, WEDGE_REASON_NO_FRESH_BEAT)

    assert result is True
    assert len(log_messages) == 1
    message = log_messages[0]
    assert "predates this child" in message
    assert "no fresh beat" in message
    assert f"wedged [{WEDGE_REASON_NO_FRESH_BEAT}]" in message
    assert "exceeds threshold" not in message
    assert len(event_calls) == 1
    _path, _kind, payload, _kwargs = event_calls[0]
    assert payload["reason"] == WEDGE_REASON_NO_FRESH_BEAT


def test_kill_message_for_beat_stale_reason_names_threshold(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess(pid=22222)
    log_messages: list[str] = []
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        clock=lambda: now,
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    heartbeat = {
        "pid": 22222,
        "last_beat_at": _iso(now - timedelta(seconds=1000)),
        "max_pass_runtime_seconds": 300,
    }
    result = wd._kill(heartbeat, WEDGE_REASON_BEAT_STALE)

    assert result is True
    assert len(log_messages) == 1
    message = log_messages[0]
    assert "exceeds threshold" in message
    assert f"wedged [{WEDGE_REASON_BEAT_STALE}]" in message
    assert len(event_calls) == 1
    _path, _kind, payload, _kwargs = event_calls[0]
    assert payload["reason"] == WEDGE_REASON_BEAT_STALE


def test_watchdog_kills_wedged_child_and_logs_event(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1000)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess(poll_results=[None])
    log_messages: list[str] = []
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=_make_clock(start, late),
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "watchdog thread did not terminate"

    assert process.killed is True
    assert wd.killed is True
    assert any("wedge-watchdog" in m for m in log_messages)
    assert any("Terminating" in m for m in log_messages)
    assert len(event_calls) == 1
    _path, kind, payload, kwargs = event_calls[0]
    assert kind == WEDGE_KILL_EVENT_KIND
    assert kwargs.get("repo") == "fleet"
    assert payload["pid"] == 12345
    assert payload["heartbeat_pid"] == 12345
    assert payload["stale_multiplier"] == WEDGE_KILL_STALE_MULTIPLIER
    assert payload["reason"] == WEDGE_REASON_BEAT_STALE


def test_watchdog_does_not_kill_healthy_child(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=10)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess(poll_results=[None, None, 0])
    log_messages: list[str] = []

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=_make_clock(start, late),
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is False
    assert wd.killed is False
    assert log_messages == []


def test_fresh_heartbeat_with_foreign_pid_is_not_residue_trampoline_regression(
    tmp_path: Path,
) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS * 10)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(late - timedelta(seconds=10)),
        max_pass_runtime_seconds=300,
        pid=999999,
    )
    process = FakeProcess(poll_results=[None, None, 0], pid=555)
    log_messages: list[str] = []

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=_make_clock(start, late),
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is False
    assert wd.killed is False
    assert log_messages == []


def test_watchdog_does_not_kill_when_no_heartbeat(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess(poll_results=[None, 0])

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=lambda: now,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is False
    assert wd.killed is False


def test_watchdog_stops_immediately_if_child_already_exited(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(now - timedelta(seconds=9999)),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess(poll_results=[0])

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=lambda: now,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is False
    assert wd.killed is False


def test_watchdog_does_not_kill_when_residue_heartbeat_within_grace(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(now - timedelta(seconds=9999)),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess(poll_results=[None, None, 0])

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=lambda: now,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is False
    assert wd.killed is False


def test_watchdog_does_not_kill_when_residue_heartbeat_has_clean_exit(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(now - timedelta(seconds=9999)),
        max_pass_runtime_seconds=300,
        exited_at=_iso(now),
    )
    process = FakeProcess(poll_results=[None, None, 0])

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=lambda: now,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=lambda *a, **k: None,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is False
    assert wd.killed is False


def test_watchdog_kills_when_residue_heartbeat_after_grace(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 1)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start - timedelta(seconds=9999)),
        max_pass_runtime_seconds=300,
        pid=11111,
    )
    process = FakeProcess(poll_results=[None], pid=22222, block_until_killed=True)
    process._wait_return = 1
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    clock = _make_clock(start, late)

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=clock,
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.killed is True
    assert wd.killed is True
    assert len(event_calls) == 1
    _path, kind, payload, _kwargs = event_calls[0]
    assert kind == WEDGE_KILL_EVENT_KIND
    assert payload["pid"] == 22222
    assert payload["heartbeat_pid"] == 11111
    assert payload["reason"] == WEDGE_REASON_NO_FRESH_BEAT


def test_watchdog_kills_when_no_heartbeat_at_all_after_grace(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS + 1)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    process = FakeProcess(poll_results=[None], pid=22222, block_until_killed=True)
    process._wait_return = 1
    log_messages: list[str] = []
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    clock = _make_clock(start, late)

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=clock,
        log=log_messages.append,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "watchdog thread did not terminate"

    assert process.killed is True
    assert process.kill_count == 1
    assert wd.killed is True
    assert any("wedge-watchdog" in m for m in log_messages)
    assert any("no heartbeat file appeared" in m for m in log_messages)
    assert not any("exceeds threshold" in m for m in log_messages)
    assert any("Terminating" in m for m in log_messages)
    assert len(event_calls) == 1
    _path, kind, payload, kwargs = event_calls[0]
    assert kind == WEDGE_KILL_EVENT_KIND
    assert kwargs.get("repo") == "fleet"
    assert payload["pid"] == 22222
    assert payload["heartbeat_pid"] is None
    assert payload["age_seconds"] is None
    assert payload["last_beat_at"] is None
    assert payload["reason"] == WEDGE_REASON_NO_HEARTBEAT


def test_watchdog_kill_failure_does_not_set_killed_and_continues(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1000)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess(poll_results=[None, 0], kill_raises=True)
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.kill_count == 0
    assert wd.killed is False
    assert event_calls == []


def test_watchdog_retries_kill_after_failure(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1000)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )
    process = FakeProcess(poll_results=[None, None], kill_raises=True)
    original_kill = process.kill

    def kill_then_succeed() -> None:
        if process._kill_raises:
            process._kill_raises = False
            raise OSError("simulated kill failure")
        original_kill()

    process.kill = kill_then_succeed  # type: ignore[method-assign]
    event_calls: list[tuple[Any, ...]] = []

    def fake_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        event_calls.append((state_path, kind, payload, kwargs))

    wd = WedgeWatchdog(
        process,  # type: ignore[arg-type]
        hb_path,
        poll_interval_seconds=0.01,
        clock=_make_clock(start, late),
        log=lambda _: None,
        sleep_func=lambda _: None,
        log_event_fn=fake_log_event,
    )
    thread = wd.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert process.kill_count == 1
    assert wd.killed is True
    assert len(event_calls) == 1
    _path, kind, payload, _kwargs = event_calls[0]
    assert kind == WEDGE_KILL_EVENT_KIND
    assert payload["pid"] == 12345
    assert payload["reason"] == WEDGE_REASON_BEAT_STALE


def test_run_fleet_supervise_loop_default_watchdog_factory_is_on() -> None:
    import inspect

    from charlie_work import fleet_dispatch

    sig = inspect.signature(run_fleet_supervise_loop)
    param = sig.parameters["wedge_watchdog_factory"]
    assert param.default is fleet_dispatch._USE_DEFAULT_WATCHDOG


def test_spawn_supervise_child_starts_watchdog_from_factory(tmp_path: Path) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1000)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )

    fake_process = FakeProcess(poll_results=[None], block_until_killed=True)
    fake_process._wait_return = 1
    created_watchdogs: list[WedgeWatchdog] = []

    def factory(process: Any) -> WedgeWatchdog:
        wd = WedgeWatchdog(
            process,
            hb_path,
            poll_interval_seconds=0.01,
            clock=_make_clock(start, late),
            log=lambda _: None,
            sleep_func=lambda _: None,
            log_event_fn=lambda *a, **k: None,
        )
        created_watchdogs.append(wd)
        return wd

    with patch("charlie_work.fleet_dispatch.subprocess.Popen", return_value=fake_process):
        exit_code = _spawn_supervise_child((), wedge_watchdog_factory=factory)

    assert exit_code == 1
    assert len(created_watchdogs) == 1
    assert created_watchdogs[0].killed is True
    assert fake_process.killed is True


def test_spawn_supervise_child_skips_watchdog_when_factory_returns_none(
    tmp_path: Path,
) -> None:
    fake_process = FakeProcess(poll_results=[None, None, 0])
    fake_process._wait_return = 0

    with patch("charlie_work.fleet_dispatch.subprocess.Popen", return_value=fake_process):
        exit_code = _spawn_supervise_child((), wedge_watchdog_factory=lambda _: None)

    assert exit_code == 0
    assert fake_process.killed is False


def test_spawn_supervise_child_no_watchdog_when_factory_is_none(tmp_path: Path) -> None:
    fake_process = FakeProcess()
    fake_process._wait_return = 0

    with patch("charlie_work.fleet_dispatch.subprocess.Popen", return_value=fake_process):
        _spawn_supervise_child((), wedge_watchdog_factory=None)

    assert fake_process.killed is False


def test_run_fleet_supervise_loop_with_disabled_watchdog_still_works() -> None:
    result = run_fleet_supervise_loop(
        spawn=lambda _n: 0,
        max_relaunches=3,
        wedge_watchdog_factory=lambda _: None,
    )
    assert result.ok is True
    assert result.data["launches"] == 1


def test_spawn_supervise_child_joins_watchdog_thread_for_delayed_event_write(
    tmp_path: Path,
) -> None:
    start = datetime.now(UTC)
    late = start + timedelta(seconds=1000)
    hb_path = tmp_path / "supervisor-heartbeat.json"
    _write_heartbeat(
        hb_path,
        last_beat_at=_iso(start),
        max_pass_runtime_seconds=300,
    )

    fake_process = FakeProcess(poll_results=[None], block_until_killed=True)
    fake_process._wait_return = 1
    event_calls: list[tuple[Any, ...]] = []

    def slow_log_event(state_path: Any, kind: str, payload: Any, **kwargs: Any) -> None:
        time.sleep(0.2)
        event_calls.append((state_path, kind, payload, kwargs))

    def factory(process: Any) -> WedgeWatchdog:
        return WedgeWatchdog(
            process,
            hb_path,
            poll_interval_seconds=0.01,
            clock=_make_clock(start, late),
            log=lambda _: None,
            sleep_func=lambda _: None,
            log_event_fn=slow_log_event,
        )

    with patch("charlie_work.fleet_dispatch.subprocess.Popen", return_value=fake_process):
        exit_code = _spawn_supervise_child((), wedge_watchdog_factory=factory)

    assert exit_code == 1
    assert len(event_calls) == 1
    _path, kind, payload, _kwargs = event_calls[0]
    assert kind == WEDGE_KILL_EVENT_KIND
    assert payload["reason"] == WEDGE_REASON_BEAT_STALE


def test_spawn_supervise_child_joins_watchdog_thread_with_10s_timeout_when_killed(
    tmp_path: Path,
) -> None:
    class _StubThread:
        def __init__(self) -> None:
            self.join_calls: list[float | None] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(timeout)

    class _StubWatchdog:
        def __init__(self, killed: bool) -> None:
            self._killed = killed
            self.thread = _StubThread()

        def start(self) -> _StubThread:
            return self.thread

        @property
        def killed(self) -> bool:
            return self._killed

    fake_process = FakeProcess(poll_results=[None])
    fake_process._wait_return = 1
    stub = _StubWatchdog(killed=True)

    with patch("charlie_work.fleet_dispatch.subprocess.Popen", return_value=fake_process):
        exit_code = _spawn_supervise_child((), wedge_watchdog_factory=lambda _p: stub)  # type: ignore[arg-type]

    assert exit_code == 1
    assert stub.thread.join_calls == [10.0]
