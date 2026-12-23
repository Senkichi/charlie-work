from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from charlie_work.config import (
    OrchestratorConfig,
    WatchdogConfig,
)
from charlie_work.worker import (
    WorkerHealth,
    WorkerView,
    classify_worker_health,
)


def test_classify_worker_health_wall_clock_slow_default(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    old_start = datetime.now(UTC) - timedelta(minutes=241)

    view = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=old_start.isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.SLOW


def test_classify_worker_health_wall_clock_runaway_with_kill(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    old_start = datetime.now(UTC) - timedelta(minutes=241)

    view = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=old_start.isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig(watchdog=WatchdogConfig(wall_clock_kill=True))
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.RUNAWAY


def test_classify_worker_health_wall_clock_within_threshold(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=60)

    view = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=recent_start.isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.HEALTHY


def test_classify_worker_health_loop_slow_default(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    events_file = tmp_path / "test.events.jsonl"
    old_tool_call = datetime.now(UTC) - timedelta(minutes=41)
    events_file.write_text(
        f'{{"type": "tool_call", "timestamp": "{old_tool_call.isoformat()}"}}\n',
        encoding="utf-8",
    )

    import os
    import time

    recent_log_time = datetime.now(UTC) - timedelta(minutes=5)
    os.utime(log_file, (time.time(), recent_log_time.timestamp()))

    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=datetime.now(UTC).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.SLOW


def test_classify_worker_health_loop_runaway_with_kill(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    events_file = tmp_path / "test.events.jsonl"
    old_tool_call = datetime.now(UTC) - timedelta(minutes=41)
    events_file.write_text(
        f'{{"type": "tool_call", "timestamp": "{old_tool_call.isoformat()}"}}\n',
        encoding="utf-8",
    )

    import os
    import time

    recent_log_time = datetime.now(UTC) - timedelta(minutes=5)
    os.utime(log_file, (time.time(), recent_log_time.timestamp()))

    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=datetime.now(UTC).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig(watchdog=WatchdogConfig(loop_kill=True))
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.RUNAWAY


def test_classify_worker_health_loop_skipped_when_log_stale(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    events_file = tmp_path / "test.events.jsonl"
    old_tool_call = datetime.now(UTC) - timedelta(minutes=41)
    events_file.write_text(
        f'{{"type": "tool_call", "timestamp": "{old_tool_call.isoformat()}"}}\n',
        encoding="utf-8",
    )

    import os
    import time

    stale_log_time = datetime.now(UTC) - timedelta(minutes=30)
    os.utime(log_file, (time.time(), stale_log_time.timestamp()))

    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=datetime.now(UTC).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.STALLED


def test_classify_worker_health_loop_devin_never_runaway(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    import os
    import time

    recent_log_time = datetime.now(UTC) - timedelta(minutes=5)
    os.utime(log_file, (time.time(), recent_log_time.timestamp()))

    view = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=datetime.now(UTC).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig(watchdog=WatchdogConfig(loop_kill=True))
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.HEALTHY


def test_classify_worker_health_loop_no_events_file(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=datetime.now(UTC).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.HEALTHY


def test_classify_worker_health_loop_claude_log_layout_runaway(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    issue_number = 42
    log_file = sessions_dir / f"issue-{issue_number}.claude.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    recent_log_time = datetime.now(UTC) - timedelta(minutes=5)
    os.utime(log_file, (time.time(), recent_log_time.timestamp()))

    events_file = sessions_dir / f"issue-{issue_number}.events.jsonl"
    old_tool_call = datetime.now(UTC) - timedelta(minutes=41)
    events_file.write_text(
        f'{{"type": "tool_call", "timestamp": "{old_tool_call.isoformat()}"}}\n',
        encoding="utf-8",
    )

    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=issue_number,
        repo_key="",
        pid=12345,
        started_at=datetime.now(UTC).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig(watchdog=WatchdogConfig(loop_kill=True))
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.RUNAWAY
