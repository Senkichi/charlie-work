from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Iterator
from typing import Any

import pytest

from charlie_work.process_utils import kill_process_tree
from charlie_work.subprocess_runner import RunResult


def _stub_reap_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    alive: dict[int, bool],
    queries: dict[int, Any],
) -> dict[str, list[Any]]:
    import charlie_work.process_utils as _pu

    sigkill_calls: list[tuple[int, int]] = []
    taskkill_calls: list[list[str]] = []
    start_queries: list[int] = []

    def fake_start(pid: int) -> float | None:
        start_queries.append(pid)
        value = queries.get(pid)
        if isinstance(value, list):
            return value.pop(0) if value else None
        return value

    def fake_alive(pid: int, expected_start_time: float | None = None) -> bool:
        if not alive.get(pid, False):
            return False
        if expected_start_time is None:
            return True
        current = _pu.get_process_start_time(pid)
        if current is None:
            return True
        return abs(current - expected_start_time) <= 1.0

    def fake_os_kill(pid: int, sig: int) -> None:
        sigkill_calls.append((pid, sig))
        alive[pid] = False

    def fake_run_captured(command: list[str], **_kwargs: Any) -> RunResult:
        taskkill_calls.append(list(command))
        try:
            killed_pid = int(command[-1])
        except (ValueError, IndexError):
            killed_pid = -1
        if killed_pid in alive:
            alive[killed_pid] = False
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "get_process_start_time", fake_start)
    monkeypatch.setattr(_pu, "is_pid_alive", fake_alive)
    monkeypatch.setattr(_pu, "run_captured", fake_run_captured)
    monkeypatch.setattr(os, "kill", fake_os_kill)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    return {"sigkill": sigkill_calls, "taskkill": taskkill_calls, "start_queries": start_queries}


@contextlib.contextmanager
def _platform(monkeypatch: pytest.MonkeyPatch, os_name: str) -> Iterator[None]:
    with monkeypatch.context() as patched:
        patched.setattr(os, "name", os_name)
        yield


def test_reap_enumerated_children_posix_sigkill_reaps_pinned_survivor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import charlie_work.orphan_sweep as _osweep

    root, child = 60101, 60102
    alive = {root: False, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: 2000.0}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)

    with _platform(monkeypatch, "posix"):
        dead = _osweep._reap_enumerated_children(root, {child: 2000.0}, frozenset(), 1000.0)

    assert dead == [child]
    assert calls["sigkill"] == [(child, 9)]
    assert calls["taskkill"] == []


@pytest.mark.parametrize("start_offset", [-0.010, 0.0, 0.005])
def test_reap_enumerated_children_posix_tolerates_start_jitter(
    monkeypatch: pytest.MonkeyPatch, start_offset: float
) -> None:
    import charlie_work.orphan_sweep as _osweep

    root, child = 60111, 60112
    child_start = 1000.0 + start_offset
    alive = {root: False, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: child_start}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)

    with _platform(monkeypatch, "posix"):
        dead = _osweep._reap_enumerated_children(root, {child: child_start}, frozenset(), 1000.0)

    assert dead == [child]
    assert calls["sigkill"] == [(child, 9)]


def test_reap_enumerated_children_survivor_of_direct_kill_not_recorded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import charlie_work.orphan_sweep as _osweep

    root, child = 60121, 60122
    alive = {root: False, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: 2000.0}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)
    monkeypatch.setattr(_osweep, "_CHILD_KILL_CONFIRM_SECONDS", 0.0)
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls["sigkill"].append((pid, sig)))

    with (
        _platform(monkeypatch, "posix"),
        caplog.at_level(logging.WARNING, logger="charlie_work"),
    ):
        dead = _osweep._reap_enumerated_children(root, {child: 2000.0}, frozenset(), 1000.0)

    assert dead == []
    assert calls["sigkill"] == [(child, 9)]
    assert any(
        "survived the tree kill and a direct kill" in r.getMessage() for r in caplog.records
    )


def test_reap_enumerated_children_survivor_warning_reports_taskkill_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import charlie_work.orphan_sweep as _osweep
    import charlie_work.process_utils as _pu

    root, child = 60131, 60132
    alive = {root: False, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: 2000.0}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)
    monkeypatch.setattr(_osweep, "_CHILD_KILL_CONFIRM_SECONDS", 0.0)

    def failed_taskkill(command: list[str], **_kwargs: Any) -> RunResult:
        calls["taskkill"].append(list(command))
        return RunResult(
            returncode=128,
            stdout="",
            stderr="ERROR: The process was not found.",
            error="command exited 128",
        )

    monkeypatch.setattr(_pu, "run_captured", failed_taskkill)

    with _platform(monkeypatch, "nt"), caplog.at_level(logging.WARNING, logger="charlie_work"):
        dead = _osweep._reap_enumerated_children(root, {child: 2000.0}, frozenset(), 1000.0)

    assert dead == []
    assert calls["taskkill"] == [["taskkill", "/T", "/F", "/PID", str(child)]]
    survivor_warnings = [
        r.getMessage()
        for r in caplog.records
        if "survived the tree kill and a direct kill" in r.getMessage()
    ]
    assert survivor_warnings
    assert "not found" in survivor_warnings[0]


@pytest.mark.parametrize("child_queries", [None, [2000.0, 2005.5]], ids=["unreadable", "drifted"])
def test_reap_enumerated_children_refuses_when_recheck_unverifiable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    child_queries: Any,
) -> None:
    import logging

    import charlie_work.orphan_sweep as _osweep

    root, child = 60141, 60142
    alive = {root: False, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: child_queries}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)

    with (
        _platform(monkeypatch, "posix"),
        caplog.at_level(logging.WARNING, logger="charlie_work"),
    ):
        dead = _osweep._reap_enumerated_children(root, {child: 2000.0}, frozenset(), 1000.0)

    assert dead == []
    assert calls["sigkill"] == []
    assert calls["taskkill"] == []
    assert any("no longer verifiable" in r.getMessage() for r in caplog.records)


def test_reap_enumerated_children_recycled_pid_recorded_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import charlie_work.orphan_sweep as _osweep

    root, child = 60151, 60152
    alive = {root: False, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: 3000.0}  # != the 2000.0 fingerprint
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)

    with _platform(monkeypatch, "posix"):
        dead = _osweep._reap_enumerated_children(root, {child: 2000.0}, frozenset(), 1000.0)

    assert dead == [child]
    assert calls["sigkill"] == []
    assert calls["taskkill"] == []


def test_reap_enumerated_children_uses_caller_supplied_root_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import charlie_work.orphan_sweep as _osweep

    root, phantom = 60161, 60162
    alive = {root: False, phantom: True}
    queries: dict[int, Any] = {phantom: 500.0}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)

    with _platform(monkeypatch, "nt"), caplog.at_level(logging.WARNING, logger="charlie_work"):
        dead = _osweep._reap_enumerated_children(root, {phantom: 500.0}, frozenset(), 1000.0)

    assert dead == []
    assert root not in calls["start_queries"]
    assert calls["taskkill"] == []
    assert any(
        "stale ParentProcessId" in r.getMessage() and "500.000 <= 1000.000" in r.getMessage()
        for r in caplog.records
    )


def test_kill_process_tree_posix_reaps_survivor_killpg_missed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import charlie_work.process_utils as _pu

    root, child = 60171, 60172
    alive = {root: True, child: True}
    queries: dict[int, Any] = {root: 1000.0, child: 2000.0}
    calls = _stub_reap_env(monkeypatch, alive=alive, queries=queries)

    monkeypatch.setattr(_pu, "_enumerate_child_pids", lambda _pid: [child])
    monkeypatch.setattr(os, "getpgid", lambda pid: 900 if pid == 0 else 500, raising=False)

    def fake_killpg(pgid: int, sig: int) -> None:
        alive[root] = False

    monkeypatch.setattr(os, "killpg", fake_killpg, raising=False)

    with _platform(monkeypatch, "posix"):
        killed = kill_process_tree(root, expected_start_time=None)

    assert killed == [root, child]
    assert calls["sigkill"] == [(child, 9)]
