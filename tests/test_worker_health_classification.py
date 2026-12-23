from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from charlie_work.config import (
    OrchestratorConfig,
    PostMortemConfig,
    WatchdogConfig,
)
from charlie_work.post_mortem import ActivitySource, RealActivityProbe
from charlie_work.worker import (
    WorkerHealth,
    WorkerView,
    classify_worker_health,
    issue_worker_liveness,
)


def test_worker_health_enum_members() -> None:
    assert WorkerHealth.HEALTHY.value == "healthy"
    assert WorkerHealth.SLOW.value == "slow"
    assert WorkerHealth.STALLED.value == "stalled"
    assert WorkerHealth.RUNAWAY.value == "runaway"
    assert WorkerHealth.DEAD.value == "dead"
    assert WorkerHealth.ORPHANED.value == "orphaned"


def test_classify_worker_health_healthy(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nStill working...", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=10)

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


def test_classify_worker_health_dead_by_terminal_marker(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nError: A tool was rejected", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=10)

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
        assert health == WorkerHealth.DEAD


def test_classify_worker_health_dead_by_liveness(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=10)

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

    with patch("charlie_work.worker_fate.is_alive", return_value=False):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.DEAD


def test_classify_worker_health_legacy_none_start_time(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=10)

    view = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=recent_start.isoformat(),
        process_start_time=None,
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


def test_classify_worker_health_custom_terminal_marker(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nCustom fatal error", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=10)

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
        config = OrchestratorConfig(
            watchdog=WatchdogConfig(terminal_error_markers=("Custom fatal error",))
        )
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.DEAD


def test_classify_worker_health_no_io_performed(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")

    recent_start = datetime.now(UTC) - timedelta(minutes=10)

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


def test_classify_worker_health_regression_test_suite_pattern(tmp_path: Path) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Running pytest...\nTest output...\nMore tests...\n", encoding="utf-8")

    events_file = tmp_path / "test.events.jsonl"
    recent_tool_call = datetime.now(UTC) - timedelta(minutes=15)
    events_file.write_text(
        f'{{"type": "tool_call", "timestamp": "{recent_tool_call.isoformat()}"}}\n',
        encoding="utf-8",
    )

    import os
    import time

    recent_log_time = datetime.now(UTC) - timedelta(minutes=10)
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
        assert health == WorkerHealth.HEALTHY


def test_classify_worker_health_malformed_started_at_claude_no_tool_calls(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text("Working on task...\n", encoding="utf-8")

    events_file = tmp_path / "test.events.jsonl"
    events_file.write_text('{"type": "ping"}\n', encoding="utf-8")

    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at="not-a-timestamp",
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
        assert isinstance(health, WorkerHealth)


def test_classify_worker_health_incident_285_routine_exit_not_stalled(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "issue-285.log"
    log_file.write_text(
        "PR: https://github.com/Senkichi/charlie-work/pull/306\n", encoding="utf-8"
    )

    now = datetime.now(UTC)
    eight_sec_ago = now - timedelta(seconds=8)
    os.utime(log_file, (time.time(), eight_sec_ago.timestamp()))

    view = WorkerView(
        adapter_kind="devin",
        issue_number=285,
        repo_key="",
        pid=28028,
        started_at=(now - timedelta(minutes=10)).isoformat(),
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=None,
                staleness_seconds=None,
                error="message_nodes query failed (schema drift?): no such column: id",
            ),
            ActivitySource(
                name="devin_per_pid_log",
                timestamp=eight_sec_ago,
                staleness_seconds=8.0,
                error=None,
            ),
        )
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=False):
        config = OrchestratorConfig()
        health = classify_worker_health(view, config, now, probe)
        assert health not in (WorkerHealth.DEAD, WorkerHealth.STALLED)


def test_issue_worker_liveness_sidecar_stalled_yields_not_live(tmp_path: Path) -> None:
    import os
    import time

    now = datetime.now(UTC)
    stall_minutes = OrchestratorConfig().watchdog.stall_minutes
    started_at = (now - timedelta(minutes=stall_minutes + 10)).isoformat()

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    worktree_dir = tmp_path / "worktree"
    worktree_dir.mkdir()
    log_file = sessions_dir / "issue-123.log"
    log_file.write_text("Working on task...\nLast line", encoding="utf-8")
    old_mtime = (now - timedelta(minutes=stall_minutes + 10)).timestamp()
    os.utime(log_file, (time.time(), old_mtime))

    sidecar = sessions_dir / "issue-123.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": 123,
                "branch": "",
                "worktree_path": str(worktree_dir),
                "prompt_path": "",
                "command": [],
                "pid": os.getpid(),
                "started_at": started_at,
                "log_path": str(log_file),
                "process_start_time": None,
            }
        ),
        encoding="utf-8",
    )

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )

    verdict = issue_worker_liveness(123, {}, sessions_dir, config, now)

    assert verdict.live is False
    assert verdict.source == "sidecar"
    assert verdict.pid == os.getpid()
    assert "alive but stalled" in verdict.reason
    assert f">{stall_minutes}m" in verdict.reason
    assert verdict.last_activity_at is not None
    assert verdict.last_activity_source == "worktree_files_mtime"


def test_issue_worker_liveness_state_conclusive_stale_yields_not_live(tmp_path: Path) -> None:
    import os
    import time

    now = datetime.now(UTC)
    stall_minutes = OrchestratorConfig().watchdog.stall_minutes
    started_at = (now - timedelta(minutes=stall_minutes + 10)).isoformat()

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    per_pid_log = logs_dir / f"devin_cli_{os.getpid()}.log"
    per_pid_log.write_text("devin session log\n", encoding="utf-8")
    old_mtime = (now - timedelta(minutes=stall_minutes + 10)).timestamp()
    os.utime(per_pid_log, (time.time(), old_mtime))

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )

    issue_state = {
        "number": 123,
        "status": "dispatched",
        "worker_pid": os.getpid(),
        "dispatched_at": started_at,
    }

    verdict = issue_worker_liveness(123, issue_state, sessions_dir, config, now)

    assert verdict.live is False
    assert verdict.source == "state"
    assert verdict.pid == os.getpid()
    assert "alive but wedged" in verdict.reason
    assert f"no real activity for >{stall_minutes}m" in verdict.reason
    assert "wall-clock" not in verdict.reason
    assert verdict.last_activity_at is not None
    assert verdict.last_activity_source == "devin_per_pid_log"
