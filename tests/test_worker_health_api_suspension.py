from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from charlie_work.config import OrchestratorConfig
from charlie_work.worker import (
    WorkerHealth,
    WorkerView,
    classify_worker_health,
)


def test_classify_worker_health_api_provider_suspended_is_dead(tmp_path: Path) -> None:
    log_file = tmp_path / "sessions" / "issue-1.claude.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "Working...\n"
        "Error: suspended due to insufficient balance, please recharge your "
        "account or check your plan and billing details.\n"
        "Retrying in 60s...\n",
        encoding="utf-8",
    )
    recent_start = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    view = WorkerView(
        adapter_kind="api",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=recent_start,
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
        provider="example",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.DEAD


def test_classify_worker_health_provider_suspended_not_for_claude_code(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "test.log"
    log_file.write_text(
        "Working...\nError: suspended due to insufficient balance, please recharge.\n",
        encoding="utf-8",
    )
    recent_start = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    view = WorkerView(
        adapter_kind="claude-code",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=recent_start,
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


def test_classify_worker_health_api_genuine_429_not_dead(tmp_path: Path) -> None:
    log_file = tmp_path / "sessions" / "issue-1.claude.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "Working...\nError: Reached overall message rate limit. resets in 5 minutes.\n",
        encoding="utf-8",
    )
    recent_start = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    view = WorkerView(
        adapter_kind="api",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=recent_start,
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
        provider="example",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.HEALTHY


def test_classify_worker_health_api_suspended_phrase_quoted_prose_not_killed(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "sessions" / "issue-1.claude.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "Reviewing PR #1426...\n"
        '    log_path.write_text("Error: suspended due to insufficient '
        'balance, please recharge your account")\n'
        "The regex matches `suspended due to insufficient balance` and "
        "`recharge your account` phrases.\n"
        "Continuing review...\n",
        encoding="utf-8",
    )
    recent_start = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    view = WorkerView(
        adapter_kind="api",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at=recent_start,
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
        provider="example",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        config = OrchestratorConfig()
        now = datetime.now(UTC)
        health = classify_worker_health(view, config, now)
        assert health == WorkerHealth.HEALTHY
