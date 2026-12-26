from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
import pytest

from _claude_adapter_fixtures import _install_fake_create_worktree
from _worker_marker_wait import read_worker_marker

from charlie_work.claude_code import launch_claude_worker


def test_launch_claude_worker_includes_start_new_session_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    popen_kwargs: dict = {}
    original_popen = subprocess.Popen

    def capture_popen(*args, **kwargs):
        popen_kwargs.update(kwargs)
        return original_popen([sys.executable, "-c", "pass"], **kwargs)

    with patch("subprocess.Popen", side_effect=capture_popen):
        launch_claude_worker(
            999,
            "agent/issue-999-start-new-session",
            "prompt",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            command_template=(sys.executable, "-c", "pass"),
        )

    if os.name != "nt":
        assert popen_kwargs.get("start_new_session") is True
        assert "creationflags" not in popen_kwargs
        assert "startupinfo" not in popen_kwargs
    else:
        assert popen_kwargs.get("start_new_session") is False
        flags = popen_kwargs.get("creationflags", 0)
        assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
        assert flags & subprocess.CREATE_NEW_CONSOLE
        assert not (flags & subprocess.CREATE_NO_WINDOW)
        assert not (flags & subprocess.DETACHED_PROCESS)
        assert not (flags & subprocess.CREATE_BREAKAWAY_FROM_JOB)
        startupinfo = popen_kwargs.get("startupinfo")
        assert startupinfo is not None
        assert startupinfo.wShowWindow == subprocess.SW_HIDE
        assert startupinfo.dwFlags & subprocess.STARTF_USESHOWWINDOW


def test_launch_claude_worker_routes_creationflags_through_hidden_console_kwargs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock, patch

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    popen_calls: list[dict] = []

    def capture_popen(*args, **kwargs):
        popen_calls.append(kwargs)
        return MagicMock(pid=12345)

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    sentinel_kwargs = {
        "creationflags": subprocess.CREATE_NEW_CONSOLE,
        "startupinfo": startupinfo,
    }
    with (
        patch("subprocess.Popen", side_effect=capture_popen),
        patch(
            "charlie_work.worker_launch.hidden_console_kwargs",
            return_value=sentinel_kwargs,
        ) as mock_helper,
    ):
        launch_claude_worker(
            998,
            "agent/issue-998-hidden-console",
            "prompt",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            command_template=(sys.executable, "-c", "pass"),
        )

    expected_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
        subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0
    )
    mock_helper.assert_called_once_with(expected_flags)
    assert popen_calls, "expected at least one Popen call from the worker launch"
    assert popen_calls[0].get("creationflags") == subprocess.CREATE_NEW_CONSOLE
    assert popen_calls[0].get("startupinfo") is startupinfo


def test_launch_claude_worker_tee_stream_json_writes_to_both_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.process_utils import is_session_stalled
    from charlie_work.worker_fate import classify_for

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    script_path = tmp_path / "fake_claude_tee.py"
    script_path.write_text(
        textwrap.dedent(
            """
            import sys
            from pathlib import Path

            data = sys.stdin.read()
            Path("worker-ran.txt").write_text(data, encoding="utf-8")
            # Output multiple lines to verify tee writes all of them
            print("line 1")
            print("line 2")
            print("line 3")
            """
        ),
        encoding="utf-8",
    )

    record = launch_claude_worker(
        160,
        "agent/issue-160-tee-test",
        "test prompt for tee",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, str(script_path)),
        tee_stream_json=True,
    )

    assert record.ok
    worktree_path = Path(record.worktree_path)

    marker_path = worktree_path / "worker-ran.txt"
    read_worker_marker(marker_path)

    log_path = Path(record.log_path)
    events_path = sessions_dir / "issue-160.events.jsonl"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            if "line 3" in log_path.read_text(
                encoding="utf-8"
            ) and "line 3" in events_path.read_text(encoding="utf-8"):
                break
        except OSError:
            pass
        time.sleep(0.05)

    assert log_path.exists(), "Log file should exist"
    assert events_path.exists(), "Events file should exist"

    log_content = log_path.read_text(encoding="utf-8")
    events_content = events_path.read_text(encoding="utf-8")

    assert len(log_content) > 0, "Log file should have content (bug would leave it empty)"
    assert len(events_content) > 0, "Events file should have content (bug would leave it empty)"

    assert "line 1" in log_content
    assert "line 2" in log_content
    assert "line 3" in log_content

    assert "line 1" in events_content
    assert "line 2" in events_content
    assert "line 3" in events_content

    is_stalled, last_line = is_session_stalled(log_path, stall_threshold_minutes=20)
    assert is_stalled is False, "Freshly written log should not be stalled"
    assert last_line is not None, "Should be able to read last line from log"

    failure_kind, throttled_until = classify_for("claude-code", log_path)
    assert failure_kind is None, "Successful run should not be classified as a failure"
    assert throttled_until is None


def test_launch_claude_worker_tee_stream_json_popen_failure_closes_handles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from unittest.mock import MagicMock, patch

    class FakeStdin:
        closed = False

        def close(self):
            self.closed = True

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    with patch("subprocess.Popen", side_effect=OSError("mock spawn failure")):
        record = launch_claude_worker(
            161,
            "agent/issue-161-tee-popen-failure",
            "prompt text",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            command_template=("claude",),
            tee_stream_json=True,
        )

    assert not record.ok
    assert record.error is not None
    assert "failed to launch tee splitter" in record.error
    assert "failed to launch claude" not in record.error

    fake_stdin = FakeStdin()
    fake_splitter = MagicMock(spec=["stdin", "pid"], stdin=fake_stdin, pid=4242)
    popen_calls: list[int] = []

    def first_popen_fails(*args, **kwargs):
        popen_calls.append(1)
        if len(popen_calls) == 1:
            return fake_splitter
        raise OSError("mock worker spawn failure")

    with patch("subprocess.Popen", side_effect=first_popen_fails):
        record = launch_claude_worker(
            162,
            "agent/issue-162-worker-popen-failure",
            "prompt text",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            command_template=("claude",),
            tee_stream_json=True,
        )

    assert not record.ok
    assert record.error is not None
    assert "failed to launch claude" in record.error
    assert fake_stdin.closed


def test_launch_claude_worker_tee_stream_json_precreates_both_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    record = launch_claude_worker(
        163,
        "agent/issue-163-tee-precreate",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, "-c", "import time; time.sleep(2)"),
        tee_stream_json=True,
    )

    assert record.ok, record.error
    assert Path(record.log_path).exists()
    events_path = sessions_dir / "issue-163.events.jsonl"
    assert events_path.exists()
    assert Path(record.log_path).stat().st_size == 0
    assert events_path.stat().st_size == 0


def test_launch_claude_worker_tee_unopenable_log_files_error_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    _install_fake_create_worktree(monkeypatch, tmp_path)

    blocking = sessions_dir / "issue-164.events.jsonl"
    blocking.mkdir()
    (blocking / "occupied.txt").write_text("make unlink in the rotation fail", encoding="utf-8")
    (sessions_dir / "issue-164.events.jsonl.1").mkdir()
    (sessions_dir / "issue-164.events.jsonl.1" / "occupied.txt").write_text(
        "rotation block", encoding="utf-8"
    )

    record = launch_claude_worker(
        164,
        "agent/issue-164-tee-unopenable",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=("claude",),
        tee_stream_json=True,
    )

    assert not record.ok
    assert record.error is not None
    assert "failed to create tee log files" in record.error
