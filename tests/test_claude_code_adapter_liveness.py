from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from _claude_adapter_fixtures import (
    _fake_claude_script,
    _install_fake_create_worktree,
)

from charlie_work import worker_fate
from charlie_work.claude_code import (
    ClaudeWorkerRecord,
    launch_claude_worker,
)


def _record_alive(record: Any) -> bool:
    return worker_fate.is_alive(record.pid, record.process_start_time)


def test_log_worker_census_emits_alive_worker_with_cap(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from charlie_work.claude_code import _get_process_start_time
    from charlie_work.workflow import _log_worker_census

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        start_time = _get_process_start_time(process.pid)
        assert start_time is not None

        record = ClaudeWorkerRecord(
            issue_number=646,
            branch="agent/issue-646-census",
            worktree_path=str(tmp_path / "worktrees" / "issue-646-census"),
            prompt_path="p.md",
            command=("x",),
            pid=process.pid,
            started_at="2026-01-01T00:00:00Z",
            log_path="log.txt",
            process_start_time=start_time,
            xdist_cap="2",
        )
        (sessions_dir / "issue-646.claude.json").write_text(
            json.dumps(record.to_dict()), encoding="utf-8"
        )

        with caplog.at_level("INFO", logger="charlie_work.dead_worker_sweep.effects_sessions"):
            _log_worker_census(sessions_dir)

        [census_record] = [r for r in caplog.records if "worker census" in r.message]
        assert "n_alive=1" in census_record.message
        assert f"pid={process.pid}" in census_record.message
        assert "worktree=" in census_record.message and "issue-646-census" in census_record.message
        assert "cap=2" in census_record.message
    finally:
        process.kill()
        process.wait(timeout=5)


def test_is_worker_alive_reflects_real_process(tmp_path: Path) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        alive_record = ClaudeWorkerRecord(
            issue_number=1,
            branch="agent/issue-1",
            worktree_path="/tmp/wt/issue-1",
            prompt_path="p.md",
            command=("x",),
            pid=process.pid,
            started_at="2026-01-01T00:00:00Z",
            log_path="log.txt",
        )
        assert _record_alive(alive_record) is True
    finally:
        process.kill()
        process.wait(timeout=5)

    dead_record = ClaudeWorkerRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/wt/issue-1",
        prompt_path="p.md",
        command=("x",),
        pid=process.pid,
        started_at="2026-01-01T00:00:00Z",
        log_path="log.txt",
    )
    assert _record_alive(dead_record) is False

    none_record = ClaudeWorkerRecord(
        issue_number=2,
        branch="agent/issue-2",
        worktree_path="/tmp/wt/issue-2",
        prompt_path="p2.md",
        command=("y",),
        pid=None,
        started_at="2026-01-01T00:00:00Z",
        log_path="log2.txt",
    )
    assert _record_alive(none_record) is False


def test_is_worker_alive_rejects_pid_recycling_mismatched_start_time(tmp_path: Path) -> None:
    from charlie_work.claude_code import _get_process_start_time

    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(2)", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, str(script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        actual_start_time = _get_process_start_time(process.pid)
        assert actual_start_time is not None

        wrong_start_time = actual_start_time - 600

        record = ClaudeWorkerRecord(
            issue_number=1,
            branch="agent/issue-1",
            worktree_path="/tmp/wt/issue-1",
            prompt_path="p.md",
            command=("x",),
            pid=process.pid,
            started_at="2026-01-01T00:00:00Z",
            log_path="log.txt",
            process_start_time=wrong_start_time,
        )

        assert _record_alive(record) is False
    finally:
        process.kill()
        process.wait(timeout=5)


def test_is_worker_alive_accepts_matching_start_time(tmp_path: Path) -> None:
    from charlie_work.claude_code import _get_process_start_time

    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(2)", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, str(script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        actual_start_time = _get_process_start_time(process.pid)
        assert actual_start_time is not None

        record = ClaudeWorkerRecord(
            issue_number=1,
            branch="agent/issue-1",
            worktree_path="/tmp/wt/issue-1",
            prompt_path="p.md",
            command=("x",),
            pid=process.pid,
            started_at="2026-01-01T00:00:00Z",
            log_path="log.txt",
            process_start_time=actual_start_time,
        )

        assert _record_alive(record) is True
    finally:
        process.kill()
        process.wait(timeout=5)


def test_is_worker_alive_legacy_record_fallback() -> None:
    record = ClaudeWorkerRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/wt/issue-1",
        prompt_path="p.md",
        command=("x",),
        pid=os.getpid(),
        started_at="2026-01-01T00:00:00Z",
        log_path="log.txt",
        process_start_time=None,
    )

    assert _record_alive(record) is True


def test_posix_stat_parse_with_spaces_in_comm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.process_utils import parse_proc_stat_starttime

    stat_line = "1234 (tmux: server) S 1 1234 1234 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 100 200 300 400 500 600 700 800 900 1000 1100 1200 1300 1400 1500 1600 1700 1800 1900 2000 21000 22000 23000 24000 25000 26000 27000 28000 29000 30000 31000 32000 33000 34000 35000 36000 37000 38000 39000 40000 41000 42000 43000 44000 45000 46000 47000 48000 49000 50000 51000 52000"

    starttime_ticks = parse_proc_stat_starttime(stat_line)
    assert starttime_ticks == 100, f"Expected starttime to be 100, got {starttime_ticks}"


def test_posix_stat_parse_with_embedded_paren_in_comm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.process_utils import parse_proc_stat_starttime

    stat_line = "1234 (tmux: (0) server) S 1 1234 1234 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 100 200 300 400 500 600 700 800 900 1000 1100 1200 1300 1400 1500 1600 1700 1800 1900 2000 21000 22000 23000 24000 25000 26000 27000 28000 29000 30000 31000 32000 33000 34000 35000 36000 37000 38000 39000 40000 41000 42000 43000 44000 45000 46000 47000 48000 49000 50000 51000 52000"

    starttime_ticks = parse_proc_stat_starttime(stat_line)
    assert starttime_ticks == 100, f"Expected starttime to be 100, got {starttime_ticks}"


def test_is_worker_alive_probe_none_treats_indeterminate_as_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import charlie_work.process_utils as process_utils

    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(2)", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, str(script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        monkeypatch.setattr(process_utils, "get_process_start_time", lambda pid: None)

        record = ClaudeWorkerRecord(
            issue_number=1,
            branch="agent/issue-1",
            worktree_path="/tmp/wt/issue-1",
            prompt_path="p.md",
            command=("x",),
            pid=process.pid,
            started_at="2026-01-01T00:00:00Z",
            log_path="log.txt",
            process_start_time=123.456,
        )

        assert _record_alive(record) is True
    finally:
        process.kill()
        process.wait(timeout=5)


def test_launch_captures_process_start_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=_fake_claude_script(tmp_path),
    )

    assert record.process_start_time is not None, (
        "launch_claude_worker must capture process_start_time at spawn time"
    )
    assert isinstance(record.process_start_time, float), (
        "process_start_time must be a float (Unix timestamp)"
    )
