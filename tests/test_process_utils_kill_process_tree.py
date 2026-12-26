from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest
from _run_captured_fakes import monkeypatch_run_captured

from charlie_work.process_utils import (
    is_pid_alive,
    kill_process_tree,
    run_captured,
)
from charlie_work.subprocess_runner import RunResult


def test_kill_process_tree_invalid_pid() -> None:
    killed = kill_process_tree(-1)
    assert killed == []

    killed = kill_process_tree(0)
    assert killed == []


def test_kill_process_tree_nonexistent_pid() -> None:
    from unittest.mock import patch

    with patch("charlie_work.process_utils._enumerate_child_pids", return_value=[]):
        killed = kill_process_tree(999999)
        assert isinstance(killed, list)


def test_kill_process_tree_start_time_verification() -> None:
    from unittest.mock import patch

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )

    try:
        from charlie_work.process_utils import parse_proc_stat_starttime
        import time

        actual_start_time = None
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            _WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, proc.pid)
            if handle:
                try:
                    creation_time = wintypes.FILETIME()
                    exit_time = wintypes.FILETIME()
                    kernel_time = wintypes.FILETIME()
                    user_time = wintypes.FILETIME()
                    if kernel32.GetProcessTimes(
                        handle,
                        ctypes.byref(creation_time),
                        ctypes.byref(exit_time),
                        ctypes.byref(kernel_time),
                        ctypes.byref(user_time),
                    ):
                        filetime = (
                            creation_time.dwHighDateTime << 32
                        ) | creation_time.dwLowDateTime
                        unix_time = filetime / 10_000_000 - 11644473600
                        actual_start_time = unix_time
                finally:
                    kernel32.CloseHandle(handle)
        else:
            try:
                with open(f"/proc/{proc.pid}/stat", "r") as f:
                    stat = f.read()
                starttime_ticks = parse_proc_stat_starttime(stat)
                if starttime_ticks is not None:
                    tick_hz = os.sysconf("SC_CLK_TCK")
                    if tick_hz <= 0:
                        tick_hz = 100
                    try:
                        with open("/proc/uptime", "r") as f:
                            uptime_seconds = float(f.read().split()[0])
                    except (OSError, ValueError, IndexError):
                        uptime_seconds = 0
                    boot_time = time.time() - uptime_seconds
                    actual_start_time = boot_time + (starttime_ticks / tick_hz)
            except (OSError, ValueError, IndexError):
                pass

        if actual_start_time is None:
            proc.terminate()
            proc.wait()
            return

        with patch("charlie_work.process_utils._enumerate_child_pids", return_value=[]):
            from charlie_work.process_utils import get_process_start_time

            assert is_pid_alive(proc.pid), (
                "fixture process was already gone before the mismatch case"
            )

            wrong_start_time = actual_start_time - 1000
            deadline_t1 = time.monotonic() + 10.0
            killed = []
            while time.monotonic() < deadline_t1:
                killed = kill_process_tree(proc.pid, wrong_start_time)
                if killed != []:
                    break
                if get_process_start_time(proc.pid) is not None:
                    break
                time.sleep(0.1)
            assert killed == [], f"wrong start time must not kill, but got killed={killed}"
            assert is_pid_alive(proc.pid), "mismatched start time must leave the process alive"

            deadline_t2 = time.monotonic() + 10.0
            killed = []
            while time.monotonic() < deadline_t2 and is_pid_alive(proc.pid):
                killed = kill_process_tree(proc.pid, actual_start_time)
                if proc.pid in killed:
                    break
                time.sleep(0.1)
            assert proc.pid in killed, (
                f"kill_process_tree did not kill {proc.pid} within retry deadline; "
                f"killed={killed}, alive={is_pid_alive(proc.pid)}"
            )

    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()


@pytest.mark.skipif(os.name != "nt", reason="Windows-only: taskkill return-code race")
def test_kill_process_tree_records_kill_when_taskkill_returncode_unexpected() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=False,
    )
    try:
        import time

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if is_pid_alive(proc.pid):
                break
            time.sleep(0.1)
        if not is_pid_alive(proc.pid):
            pytest.skip("fixture process failed to start")

        from charlie_work.process_utils import get_process_start_time

        actual_start_time = get_process_start_time(proc.pid)
        if actual_start_time is None:
            pytest.skip("could not read fixture process start time")

        def fake_run_captured(*args: Any, **kwargs: Any) -> RunResult:
            if args and isinstance(args[0], list) and "taskkill" in args[0]:
                proc.terminate()
                proc.wait()
                return RunResult(returncode=128, stdout="", stderr="", error="command exited 128")
            return run_captured(*args, **kwargs)

        with patch("charlie_work.process_utils.run_captured", side_effect=fake_run_captured):
            with patch("charlie_work.process_utils._enumerate_child_pids", return_value=[]):
                killed = kill_process_tree(proc.pid, actual_start_time)

        assert proc.pid in killed, (
            f"kill_process_tree must record the PID as killed when the process "
            f"is dead even if taskkill returned an unexpected exit code; "
            f"killed={killed}"
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()


def test_kill_process_tree_own_group_guard_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    own_pid, target_pid = 424242, 555
    monkeypatch.setattr("os.getpid", lambda: own_pid, raising=False)

    monkeypatch.setattr(
        "charlie_work.process_utils._ancestor_guard_exempt_pids",
        lambda: frozenset({own_pid}),
        raising=False,
    )
    monkeypatch.setattr(
        "charlie_work.process_utils.os.getpgid",
        lambda pid: 700 if pid in (0, target_pid) else 900,
        raising=False,
    )
    monkeypatch.setattr(
        "charlie_work.process_utils._enumerate_fingerprinted_children", lambda _pid: {}
    )

    kill_attempts: list[Any] = []
    monkeypatch.setattr(
        "charlie_work.process_utils.os.killpg",
        lambda pgid, sig: kill_attempts.append((pgid, sig)),
        raising=False,
    )

    with monkeypatch.context() as patched:
        patched.setattr("charlie_work.process_utils.os.name", "posix")
        killed = kill_process_tree(target_pid)
    assert killed == []
    assert kill_attempts == []


def test_kill_process_tree_self_pid_exempt(monkeypatch: Any) -> None:
    own_pid = 424242
    monkeypatch.setattr("os.getpid", lambda: own_pid, raising=False)

    def fake_getpgid(pid: int) -> int:
        return 100 if pid == own_pid else 200

    monkeypatch.setattr("charlie_work.process_utils.os.getpgid", fake_getpgid, raising=False)

    monkeypatch.setattr("charlie_work.process_utils._enumerate_child_pids", lambda _pid: [])

    kill_attempts: list[Any] = []

    def fake_subprocess_run(cmd, **kwargs):
        kill_attempts.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch_run_captured(monkeypatch, fake_subprocess_run)

    def fake_killpg(pgid: int, sig: int) -> None:
        kill_attempts.append((pgid, sig))

    monkeypatch.setattr("charlie_work.process_utils.os.killpg", fake_killpg, raising=False)

    with monkeypatch.context() as patched:
        patched.setattr("charlie_work.process_utils.os.name", "posix")
        killed = kill_process_tree(own_pid)
    assert killed == []
    assert kill_attempts == []


def test_kill_process_tree_enumerates_children(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import threading
    import time

    import charlie_work.process_utils as _pu

    python = getattr(sys, "_base_executable", sys.executable)
    parent_proc = subprocess.Popen(
        [
            python,
            "-c",
            "import subprocess, sys, time; "
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            "print(f'CHILD {child.pid}', flush=True); "
            "time.sleep(120)",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=(os.name != "nt"),
    )

    child_pid: int | None = None

    try:
        reported: list[int] = []

        def _read_reported_child() -> None:
            assert parent_proc.stdout is not None
            parts = parent_proc.stdout.readline().split()
            if len(parts) == 2 and parts[0] == "CHILD" and parts[1].isdigit():
                reported.append(int(parts[1]))

        reader = threading.Thread(target=_read_reported_child, daemon=True)
        reader.start()
        reader.join(timeout=10.0)
        if not reported:
            if parent_proc.poll() is not None:
                pytest.skip(f"parent process {parent_proc.pid} exited before reporting a child")
            pytest.skip(
                f"parent process {parent_proc.pid} did not report a child pid within the deadline"
            )
        child_pid = reported[0]

        from charlie_work.process_utils import get_process_start_time

        child_start = get_process_start_time(child_pid)
        if child_start is None:
            pytest.skip(f"could not read reported child {child_pid}'s start time")
        if parent_proc.poll() is not None or not is_pid_alive(child_pid, child_start):
            pytest.skip(
                f"fixture died before the kill (parent={parent_proc.poll()}, child={child_pid})"
            )

        enumerate_calls: list[int] = []
        _real_enumerate = _pu._enumerate_child_pids

        def _spy_enumerate(spy_pid: int) -> list[int]:
            enumerate_calls.append(spy_pid)
            return _real_enumerate(spy_pid)

        monkeypatch.setattr(_pu, "_enumerate_child_pids", _spy_enumerate)

        with caplog.at_level(logging.WARNING, logger="charlie_work"):
            killed = kill_process_tree(parent_proc.pid, expected_start_time=None)
        warnings = "; ".join(r.getMessage() for r in caplog.records) or "<none>"

        assert parent_proc.pid in killed, (
            f"parent {parent_proc.pid} not in killed={killed}; "
            f"kill_process_tree warnings: {warnings}"
        )

        assert parent_proc.pid in enumerate_calls, (
            f"kill_process_tree did not call _enumerate_child_pids for "
            f"parent {parent_proc.pid}; enumeration was skipped; "
            f"kill_process_tree warnings: {warnings}"
        )

        child_dead = False
        child_deadline = time.monotonic() + 5.0
        while time.monotonic() < child_deadline:
            if not is_pid_alive(child_pid, child_start):
                child_dead = True
                break
            time.sleep(0.1)
        assert child_dead, (
            f"child {child_pid} still alive after kill_process_tree; "
            f"tree kill did not reach the child; killed={killed}; "
            f"parent_poll={parent_proc.poll()}; "
            f"kill_process_tree warnings: {warnings}"
        )
    finally:
        if parent_proc.poll() is None:
            parent_proc.terminate()
            parent_proc.wait()

        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGTERM)
            except OSError:
                pass


def _stub_kill_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    children: list[int],
    alive: dict[int, bool],
    starts: dict[int, float | None],
    taskkill_calls: list[list[str]],
) -> None:
    import charlie_work.process_utils as _pu

    def fake_enumerate(pid: int) -> list[int]:
        return list(children)

    def fake_start(pid: int) -> float | None:
        return starts.get(pid)

    def fake_alive(pid: int, expected_start_time: float | None = None) -> bool:
        if not alive.get(pid, False):
            return False
        if expected_start_time is not None:
            current = starts.get(pid)
            return current is not None and abs(current - expected_start_time) <= 1.0
        return True

    def fake_run_captured(command: list[str], **_kwargs: Any) -> RunResult:
        taskkill_calls.append(list(command))
        try:
            killed_pid = int(command[-1])
        except (ValueError, IndexError):
            killed_pid = -1
        if killed_pid in alive:
            alive[killed_pid] = False
            if "/T" in command:
                for child in children:
                    alive[child] = False
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "_enumerate_child_pids", fake_enumerate)
    monkeypatch.setattr(_pu, "get_process_start_time", fake_start)
    monkeypatch.setattr(_pu, "is_pid_alive", fake_alive)
    monkeypatch.setattr(_pu, "run_captured", fake_run_captured)
    monkeypatch.setattr(_pu.os, "name", "nt", raising=False)


def test_kill_process_tree_reaps_survivor_when_root_died_before_taskkill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import charlie_work.process_utils as _pu

    root, child = 60001, 60002
    children = [child]
    alive = {root: False, child: True}
    starts = {root: 1000.0, child: 2000.0}
    taskkill_calls: list[list[str]] = []
    _stub_kill_env(
        monkeypatch,
        children=children,
        alive=alive,
        starts=starts,
        taskkill_calls=taskkill_calls,
    )

    def dead_root_run_captured(command: list[str], **_kwargs: Any) -> RunResult:
        taskkill_calls.append(list(command))
        if int(command[-1]) == root:
            return RunResult(returncode=128, stdout="", stderr="not found", error="exit 128")
        alive[int(command[-1])] = False
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "run_captured", dead_root_run_captured)

    killed = kill_process_tree(root, expected_start_time=None)

    assert killed == [root, child]
    assert ["taskkill", "/T", "/F", "/PID", str(child)] in taskkill_calls


def test_kill_process_tree_records_child_dead_with_root_without_extra_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, child = 60011, 60012
    children = [child]
    alive = {root: True, child: True}
    starts = {root: 1000.0, child: 2000.0}
    taskkill_calls: list[list[str]] = []
    _stub_kill_env(
        monkeypatch,
        children=children,
        alive=alive,
        starts=starts,
        taskkill_calls=taskkill_calls,
    )

    killed = kill_process_tree(root, expected_start_time=None)

    assert killed == [root, child]
    assert taskkill_calls == [["taskkill", "/T", "/F", "/PID", str(root)]]


def test_kill_process_tree_refuses_unpinned_surviving_child(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import charlie_work.process_utils as _pu

    root, child = 60021, 60022
    children = [child]
    alive = {root: True, child: True}
    starts = {root: 1000.0, child: None}
    taskkill_calls: list[list[str]] = []
    _stub_kill_env(
        monkeypatch,
        children=children,
        alive=alive,
        starts=starts,
        taskkill_calls=taskkill_calls,
    )
    alive[child] = True

    def sparing_run_captured(command: list[str], **_kwargs: Any) -> RunResult:
        taskkill_calls.append(list(command))
        if int(command[-1]) == root:
            alive[root] = False
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "run_captured", sparing_run_captured)

    with caplog.at_level(logging.WARNING, logger="charlie_work"):
        killed = kill_process_tree(root, expected_start_time=None)

    assert killed == [root]
    assert ["taskkill", "/T", "/F", "/PID", str(child)] not in taskkill_calls
    assert any("no start-time fingerprint" in r.getMessage() for r in caplog.records)


def test_kill_process_tree_refuses_child_predating_its_parent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import charlie_work.process_utils as _pu

    root, phantom = 60031, 60032
    children = [phantom]
    alive = {root: True, phantom: True}
    starts = {root: 1000.0, phantom: 500.0}
    taskkill_calls: list[list[str]] = []
    _stub_kill_env(
        monkeypatch,
        children=children,
        alive=alive,
        starts=starts,
        taskkill_calls=taskkill_calls,
    )
    alive[phantom] = True

    def sparing_run_captured(command: list[str], **_kwargs: Any) -> RunResult:
        taskkill_calls.append(list(command))
        if int(command[-1]) == root:
            alive[root] = False
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "run_captured", sparing_run_captured)

    with caplog.at_level(logging.WARNING, logger="charlie_work"):
        killed = kill_process_tree(root, expected_start_time=None)

    assert killed == [root]
    assert ["taskkill", "/T", "/F", "/PID", str(phantom)] not in taskkill_calls
    assert any("stale ParentProcessId" in r.getMessage() for r in caplog.records)


def test_kill_process_tree_refuses_enumerated_caller_ancestor(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import charlie_work.process_utils as _pu

    root, ancestor = 60041, 60042
    children = [ancestor]
    alive = {root: True, ancestor: True}
    starts = {root: 1000.0, ancestor: 2000.0}
    taskkill_calls: list[list[str]] = []
    _stub_kill_env(
        monkeypatch,
        children=children,
        alive=alive,
        starts=starts,
        taskkill_calls=taskkill_calls,
    )
    monkeypatch.setattr(_pu, "_self_ancestor_pids", lambda: frozenset({ancestor}))
    alive[ancestor] = True

    def sparing_run_captured(command: list[str], **_kwargs: Any) -> RunResult:
        taskkill_calls.append(list(command))
        if int(command[-1]) == root:
            alive[root] = False
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(_pu, "run_captured", sparing_run_captured)

    with caplog.at_level(logging.WARNING, logger="charlie_work"):
        killed = kill_process_tree(root, expected_start_time=None)

    assert killed == [root]
    assert ["taskkill", "/T", "/F", "/PID", str(ancestor)] not in taskkill_calls
    assert any("caller ancestor" in r.getMessage() for r in caplog.records)
