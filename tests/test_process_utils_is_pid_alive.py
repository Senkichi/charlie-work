from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from charlie_work.process_utils import is_pid_alive


def test_is_pid_alive_true_for_live_process(tmp_path: Path) -> None:
    from charlie_work.process_utils import get_process_start_time

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )
    try:
        start_time = get_process_start_time(proc.pid)
        assert start_time is not None
        assert is_pid_alive(proc.pid, start_time) is True
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_is_pid_alive_false_for_dead_process() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc.wait(timeout=5)
    assert is_pid_alive(proc.pid) is False


def test_is_pid_alive_false_for_mismatched_start_time(tmp_path: Path) -> None:
    from charlie_work.process_utils import get_process_start_time

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )
    try:
        start_time = get_process_start_time(proc.pid)
        assert start_time is not None
        assert is_pid_alive(proc.pid, start_time - 600) is False
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_is_pid_alive_treats_start_time_none_as_indeterminate(tmp_path: Path) -> None:
    from unittest.mock import patch

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )
    try:
        with patch("charlie_work.process_utils.get_process_start_time", return_value=None):
            assert is_pid_alive(proc.pid, 123.456) is True
    finally:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_is_pid_alive_false_for_protected_system_process() -> None:
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    _WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    candidate_pids = [4]
    protected_pid: int | None = None
    for candidate in candidate_pids:
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, candidate)
        if not handle:
            if kernel32.GetLastError() == 5:
                protected_pid = candidate
                break
        else:
            kernel32.CloseHandle(handle)

    if protected_pid is None:
        pytest.skip("no protected PID discoverable on this host")

    assert is_pid_alive(protected_pid, 123.456) is False
    assert is_pid_alive(protected_pid) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_is_pid_alive_access_denied_returns_false_with_monkeypatched_openprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeKernel32:
        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            return 0

        def GetLastError(self) -> int:
            return 5

        def CloseHandle(self, handle: int) -> int:
            return 1

        def GetExitCodeProcess(self, handle: int, exit_code: Any) -> int:
            return 0

    fake = _FakeKernel32()
    import ctypes

    monkeypatch.setattr(ctypes.windll, "kernel32", fake, raising=False)

    assert is_pid_alive(6262, 123.456) is False
    assert is_pid_alive(6262) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_is_pid_alive_invalid_parameter_dead_pid_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeKernel32:
        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            return 0

        def GetLastError(self) -> int:
            return 87

        def CloseHandle(self, handle: int) -> int:
            return 1

        def GetExitCodeProcess(self, handle: int, exit_code: Any) -> int:
            return 0

    fake = _FakeKernel32()
    import ctypes

    monkeypatch.setattr(ctypes.windll, "kernel32", fake, raising=False)

    assert is_pid_alive(999999, 123.456) is False
    assert is_pid_alive(999999) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only: ctypes.windll kernel32 stub")
def test_is_pid_alive_get_exit_code_failure_fallthrough_uses_start_time_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeKernel32:
        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            return 1

        def GetLastError(self) -> int:
            return 0

        def GetExitCodeProcess(self, handle: int, exit_code: Any) -> int:
            return 0

        def CloseHandle(self, handle: int) -> int:
            return 1

    fake = _FakeKernel32()
    import ctypes

    monkeypatch.setattr(ctypes.windll, "kernel32", fake, raising=False)

    matching_start = 1000.0
    mismatched_start = 5000.0

    with patch(
        "charlie_work.process_utils.get_process_start_time",
        return_value=matching_start,
    ):
        assert is_pid_alive(6262, matching_start) is True

    with patch(
        "charlie_work.process_utils.get_process_start_time",
        return_value=mismatched_start,
    ):
        assert is_pid_alive(6262, matching_start) is False


def test_is_pid_alive_posix_permission_error_fallthrough_uses_start_time_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("charlie_work.process_utils.sys.platform", "linux")

    def fake_kill(pid: int, sig: int) -> None:
        raise PermissionError("simulated: process exists but cannot signal")

    monkeypatch.setattr("charlie_work.process_utils.os.kill", fake_kill)

    matching_start = 1000.0
    mismatched_start = 5000.0

    with patch(
        "charlie_work.process_utils.get_process_start_time",
        return_value=matching_start,
    ):
        assert is_pid_alive(6262, matching_start) is True

    with patch(
        "charlie_work.process_utils.get_process_start_time",
        return_value=mismatched_start,
    ):
        assert is_pid_alive(6262, matching_start) is False
