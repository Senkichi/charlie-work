from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import charlie_work.process_utils as process_utils
from charlie_work.process_utils import is_session_stalled


def _windows_enumeration_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Force the ``os.name == "nt"`` branch and record every spawned command.

    ``process_utils``'s own ``subprocess``/``shutil`` bindings are replaced —
    the shared modules are never touched (the ``test_posix_process_ports``
    convention), and ``subprocess.run``'s replacement records argv so a test
    can assert the PowerShell CIM leg was — or was not — reached.
    """
    spawned: list[str] = []
    monkeypatch.setattr(process_utils, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        process_utils,
        "subprocess",
        SimpleNamespace(
            run=lambda argv, **_k: (
                spawned.append(argv[0]) or SimpleNamespace(stdout="", returncode=0)
            ),
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    monkeypatch.setattr(
        process_utils,
        "shutil",
        SimpleNamespace(which=lambda name: name),
    )
    return spawned


def test_enumerate_child_pids_on_windows_reads_the_bulk_ppid_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Child enumeration must not spawn PowerShell when the bulk table reads.

    The ``Get-CimInstance Win32_Process`` spawn this replaces swings from
    ~0.3 s to its 5 s timeout under host load — the latency the ledger flagged
    in ``test_timeout_kills_grandchild_holding_pipes`` (issue #3291, same
    failure shape as #2597). The bulk ppid table answers the same
    ``ParentProcessId`` question in one syscall.
    """
    spawned = _windows_enumeration_spy(monkeypatch)
    monkeypatch.setattr(
        process_utils,
        "_optional_bulk_ppid_map",
        lambda: {777: 501, 778: 501, 900: 2},
        raising=False,
    )
    assert process_utils._enumerate_child_pids(501) == [777, 778]
    assert process_utils._enumerate_child_pids(2) == [900]
    assert spawned == []


def test_enumerate_child_pids_windows_falls_back_to_cim_without_bulk_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform with no bulk ``ppid`` table keeps the PowerShell CIM leg."""
    spawned = _windows_enumeration_spy(monkeypatch)
    monkeypatch.setattr(process_utils, "_optional_bulk_ppid_map", lambda: None, raising=False)
    monkeypatch.setattr(
        process_utils,
        "subprocess",
        SimpleNamespace(
            run=lambda argv, **_k: (
                spawned.append(argv[0]) or SimpleNamespace(stdout="777\n778\n", returncode=0)
            ),
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    assert process_utils._enumerate_child_pids(501) == [777, 778]
    assert spawned == ["powershell"]


def test_enumerate_child_pids_windows_falls_back_to_cim_on_map_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed bulk read degrades to the CIM leg, never raises (#3291)."""
    spawned = _windows_enumeration_spy(monkeypatch)

    def _boom() -> dict[int, int]:
        raise OSError("toolhelp snapshot failed")

    monkeypatch.setattr(process_utils, "_optional_bulk_ppid_map", _boom, raising=False)
    monkeypatch.setattr(
        process_utils,
        "subprocess",
        SimpleNamespace(
            run=lambda argv, **_k: (
                spawned.append(argv[0]) or SimpleNamespace(stdout="555\n", returncode=0)
            ),
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    assert process_utils._enumerate_child_pids(1) == [555]
    assert spawned == ["powershell"]


def test_is_session_stalled_with_old_mtime(tmp_path: Path) -> None:
    """Test that a session is stalled when log mtime is older than threshold."""
    log_file = tmp_path / "test.log"
    log_file.write_text("some log content\n", encoding="utf-8")

    # Set mtime to 25 minutes ago (older than default 20 minute threshold)
    old_time = datetime.now(UTC) - timedelta(minutes=25)
    timestamp = old_time.timestamp()
    os.utime(log_file, (timestamp, timestamp))

    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is True
    assert last_line == "some log content"


def test_is_session_stalled_with_fresh_mtime(tmp_path: Path) -> None:
    """Test that a session is not stalled when log mtime is recent."""
    log_file = tmp_path / "test.log"
    log_file.write_text("some log content\n", encoding="utf-8")

    # Set mtime to 5 minutes ago (younger than 20 minute threshold)
    recent_time = datetime.now(UTC) - timedelta(minutes=5)
    timestamp = recent_time.timestamp()
    os.utime(log_file, (timestamp, timestamp))

    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is False
    assert last_line == "some log content"


def test_is_session_stalled_with_terminal_error_marker(tmp_path: Path) -> None:
    """Test that a session is stalled when log ends with terminal error marker."""
    log_file = tmp_path / "test.log"
    log_file.write_text("some log content\nError: A tool was rejected\n", encoding="utf-8")

    # Even with fresh mtime, terminal error should trigger stall
    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is True
    assert last_line == "Error: A tool was rejected"


def test_is_session_stalled_with_agent_error_marker(tmp_path: Path) -> None:
    """Test that a session is stalled when log ends with Agent error marker."""
    log_file = tmp_path / "test.log"
    log_file.write_text(
        "some log content\nError: Agent error: something failed\n", encoding="utf-8"
    )

    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is True
    assert last_line == "Error: Agent error: something failed"


def test_is_session_stalled_healthy_session(tmp_path: Path) -> None:
    """Test that a healthy session (recent log, no terminal marker) is not stalled."""
    log_file = tmp_path / "test.log"
    log_file.write_text("working on issue\nmaking progress\n", encoding="utf-8")

    # Fresh mtime, no terminal error
    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is False
    assert last_line == "making progress"


def test_is_session_stalled_retry_message_not_stalled(tmp_path: Path) -> None:
    """Test that a retry-style error message with fresh mtime does NOT trigger stall."""
    log_file = tmp_path / "test.log"
    log_file.write_text("Retrying after Error: connection reset\n", encoding="utf-8")

    # Fresh mtime, retry message should not trigger stall (not a terminal error)
    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is False
    assert last_line == "Retrying after Error: connection reset"


def test_is_session_stalled_nonexistent_log(tmp_path: Path) -> None:
    """Test that a non-existent log file is not considered stalled."""
    log_file = tmp_path / "nonexistent.log"

    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    assert is_stalled is False
    assert last_line is None


def test_is_session_stalled_empty_log(tmp_path: Path) -> None:
    """Test that an empty log file is handled correctly."""
    log_file = tmp_path / "empty.log"
    log_file.write_text("", encoding="utf-8")

    is_stalled, last_line = is_session_stalled(log_file, stall_threshold_minutes=20)
    # Empty log with fresh mtime should not be stalled
    assert is_stalled is False
    assert last_line is None


def test_is_session_stalled_custom_terminal_markers(tmp_path: Path) -> None:
    """Test that is_session_stalled uses custom terminal_error_markers when provided."""
    log_file = tmp_path / "test.log"
    log_file.write_text("some log content\nCustom fatal error\n", encoding="utf-8")

    # Default markers should not trigger stall
    is_stalled, last_line = is_session_stalled(
        log_file, stall_threshold_minutes=20, terminal_error_markers=None
    )
    assert is_stalled is False
    assert last_line == "Custom fatal error"

    # Custom marker should trigger stall
    is_stalled, last_line = is_session_stalled(
        log_file,
        stall_threshold_minutes=20,
        terminal_error_markers=("Custom fatal error",),
    )
    assert is_stalled is True
    assert last_line == "Custom fatal error"


def test_is_session_stalled_default_markers_backward_compat(tmp_path: Path) -> None:
    """Test that is_session_stalled with None markers uses the default hardcoded list for backward compatibility."""
    log_file = tmp_path / "test.log"
    log_file.write_text("some log content\nError: A tool was rejected\n", encoding="utf-8")

    # None should use default markers
    is_stalled, last_line = is_session_stalled(
        log_file, stall_threshold_minutes=20, terminal_error_markers=None
    )
    assert is_stalled is True
    assert last_line == "Error: A tool was rejected"

    # Explicit default markers should behave the same
    is_stalled, last_line = is_session_stalled(
        log_file,
        stall_threshold_minutes=20,
        terminal_error_markers=("Error: A tool was rejected", "Error: Agent error:"),
    )
    assert is_stalled is True
    assert last_line == "Error: A tool was rejected"
