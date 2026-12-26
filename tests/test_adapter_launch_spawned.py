"""Unit contract for the shared spawned launch phase."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from charlie_work import launch_post_spawn, worker_fate
from charlie_work.adapter_launch import (
    SidecarWriteFailed,
    SpawnOps,
    SpawnedWorker,
    complete_launch,
    spawn_ops_for,
)
from charlie_work.adapter_launch import spawned as spawned_phase
from charlie_work.process_utils import worker_terminal_status_path

PID = 4242
START_TIME = 1_700_000_000.0
SESSION_ID = "sess-1"


class _FakeProcess:
    pid = PID

    def poll(self) -> int:
        return 0

    def wait(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the spawned launch phase must never block on the Worker")

    communicate = wait


@dataclass(frozen=True)
class _Record:
    pid: int
    process_start_time: float | None

    def to_dict(self) -> dict[str, Any]:
        return {"pid": self.pid, "process_start_time": self.process_start_time}


def _recording_ops(
    events: list[Any],
    *,
    marker_error: OSError | None = None,
    watcher_error: RuntimeError | None = None,
    sidecar_error: BaseException | None = None,
) -> SpawnOps:
    def process_start_time(pid: int) -> float | None:
        events.append(("start_time", pid))
        return START_TIME

    def start_watcher(process: Any, outcome_worktree: Path | None) -> None:
        events.append(("watcher", process, outcome_worktree))
        if watcher_error is not None:
            raise watcher_error

    def write_marker(
        checkout_path: Path,
        pid: int,
        session_id: str,
        *,
        process_start_time: float | None,
    ) -> None:
        events.append(("marker", checkout_path, pid, session_id, process_start_time))
        if marker_error is not None:
            raise marker_error

    def write_sidecar(payload: dict[str, Any]) -> None:
        events.append(("sidecar", payload))
        if sidecar_error is not None:
            raise sidecar_error

    return SpawnOps(process_start_time, start_watcher, write_marker, write_sidecar)


def _drive(tmp_path: Path, events: list[Any], ops: SpawnOps) -> SimpleNamespace:
    process = _FakeProcess()
    checkout_path = tmp_path / "checkout"
    outcome_worktree = tmp_path / "outcome"
    record = _Record(pid=PID, process_start_time=START_TIME)

    def record_for(spawned: SpawnedWorker) -> _Record:
        events.append(("record_for", spawned))
        return record

    def announce(spawned: SpawnedWorker) -> None:
        events.append(("announce", spawned))

    result = complete_launch(
        process,  # type: ignore[arg-type]
        checkout_path=checkout_path,
        session_id=SESSION_ID,
        outcome_worktree=outcome_worktree,
        record_for=record_for,
        ops=ops,
        announce=announce,
    )
    return SimpleNamespace(
        result=result,
        process=process,
        checkout_path=checkout_path,
        outcome_worktree=outcome_worktree,
        record=record,
    )


def test_complete_launch_runs_steps_in_order(tmp_path: Path) -> None:
    events: list[Any] = []
    outcome = _drive(tmp_path, events, _recording_ops(events))

    spawned = SpawnedWorker(PID, START_TIME)
    assert events == [
        ("start_time", PID),
        ("watcher", outcome.process, outcome.outcome_worktree),
        ("marker", outcome.checkout_path, PID, SESSION_ID, START_TIME),
        ("announce", spawned),
        ("record_for", spawned),
        ("sidecar", {"pid": PID, "process_start_time": START_TIME}),
    ]
    assert outcome.result is outcome.record


def test_complete_launch_swallows_marker_oserror(tmp_path: Path) -> None:
    events: list[Any] = []
    outcome = _drive(tmp_path, events, _recording_ops(events, marker_error=OSError("denied")))

    assert outcome.result is outcome.record
    assert events[-1] == ("sidecar", {"pid": PID, "process_start_time": START_TIME})


def test_complete_launch_watcher_failure_is_logged_and_launch_continues(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[Any] = []
    ops = _recording_ops(events, watcher_error=RuntimeError("can't start new thread"))

    with caplog.at_level(logging.WARNING, logger="charlie_work.launch_post_spawn"):
        outcome = _drive(tmp_path, events, ops)

    assert outcome.result is outcome.record
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "charlie_work.launch_post_spawn" and record.levelno == logging.WARNING
    ]
    assert any(str(PID) in message and "can't start new thread" in message for message in warnings)
    assert events[-1] == ("sidecar", {"pid": PID, "process_start_time": START_TIME})


def test_complete_launch_sidecar_write_failure_stops_worker_and_returns_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    abort_calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        launch_post_spawn,
        "abort_spawned_worker",
        lambda *args: abort_calls.append(args),
    )
    ops = _recording_ops(events, sidecar_error=OSError("write denied"))

    outcome = _drive(tmp_path, events, ops)

    assert abort_calls == [(PID, START_TIME, outcome.checkout_path, SESSION_ID)]
    assert isinstance(outcome.result, SidecarWriteFailed)
    assert outcome.result.record is outcome.record
    assert outcome.result.spawned == SpawnedWorker(PID, START_TIME)
    assert outcome.result.error.startswith("post-spawn Sidecar write failed: ")
    assert "write denied" in outcome.result.error


def test_complete_launch_non_oserror_from_sidecar_write_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Any] = []
    abort_calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        launch_post_spawn,
        "abort_spawned_worker",
        lambda *args: abort_calls.append(args),
    )
    ops = _recording_ops(events, sidecar_error=TypeError("not a mapping"))

    with pytest.raises(TypeError, match="not a mapping"):
        _drive(tmp_path, events, ops)

    assert abort_calls == []


@pytest.mark.parametrize(
    "mode",
    ["success", "marker_error", "watcher_error", "sidecar_error", "type_error"],
)
def test_complete_launch_never_waits_on_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(launch_post_spawn, "abort_spawned_worker", lambda *args: None)
    events: list[Any] = []
    errors = {
        "success": {},
        "marker_error": {"marker_error": OSError("denied")},
        "watcher_error": {"watcher_error": RuntimeError("no thread")},
        "sidecar_error": {"sidecar_error": OSError("write denied")},
        "type_error": {"sidecar_error": TypeError("not a mapping")},
    }
    ops = _recording_ops(events, **errors[mode])

    if mode == "type_error":
        with pytest.raises(TypeError, match="not a mapping"):
            _drive(tmp_path, events, ops)
        return

    outcome = _drive(tmp_path, events, ops)
    if mode == "sidecar_error":
        assert isinstance(outcome.result, SidecarWriteFailed)
    else:
        assert outcome.result is outcome.record


def _record_watcher_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[Any, ...]], object]:
    calls: list[tuple[Any, ...]] = []
    token = object()

    def fake_start_watcher(
        process: Any, path: Path, *, worktree_path: Path | None = None
    ) -> object:
        calls.append((process, path, worktree_path))
        return token

    monkeypatch.setattr(spawned_phase, "start_terminal_status_watcher", fake_start_watcher)
    return calls, token


def test_spawn_ops_watcher_skipped_when_profile_undeclares_terminal_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, _token = _record_watcher_starts(monkeypatch)
    original = worker_fate.profile_for
    profile = original("devin")
    assert profile is not None
    flipped = replace(profile, writes_terminal_record=False)
    monkeypatch.setattr(
        worker_fate,
        "profile_for",
        lambda kind: flipped if kind == "devin" else original(kind),
    )

    ops = spawn_ops_for("devin", tmp_path, 7)

    assert ops.start_watcher(_FakeProcess(), tmp_path / "outcome") is None  # type: ignore[arg-type]
    assert calls == []


def test_spawn_ops_watcher_started_when_profile_lookup_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, token = _record_watcher_starts(monkeypatch)

    def raise_lookup(kind: str) -> Any:
        raise RuntimeError("profile registry unavailable")

    monkeypatch.setattr(worker_fate, "profile_for", raise_lookup)
    ops = spawn_ops_for("devin", tmp_path, 7)
    process = _FakeProcess()

    assert ops.start_watcher(process, tmp_path / "outcome") is token  # type: ignore[arg-type]
    assert len(calls) == 1


@pytest.mark.parametrize("kind", ["devin", "claude-code", "api", "opencode"])
def test_spawn_ops_watcher_path_uses_terminal_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    calls, token = _record_watcher_starts(monkeypatch)
    profile = worker_fate.profile_for(kind)
    assert profile is not None and profile.sidecar is not None
    ops = spawn_ops_for(kind, tmp_path, 7)
    process = _FakeProcess()
    outcome_worktree = tmp_path / "outcome"

    assert ops.start_watcher(process, outcome_worktree) is token  # type: ignore[arg-type]

    assert calls == [
        (
            process,
            worker_terminal_status_path(tmp_path, 7, profile.sidecar.terminal_suffix),
            outcome_worktree,
        )
    ]
