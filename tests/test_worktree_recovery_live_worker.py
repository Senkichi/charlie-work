from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _sessions_db_fixtures import make_sessions_db
from _worktree_fixtures import _git, _init_repo
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    PostMortemConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.process_utils import get_process_start_time
from charlie_work import worktree as worktree_module
from charlie_work.worktree import (
    WorktreeInfo,
    LiveWorkerRedispatchError,
    _default_worktrees_dir,
    create_worktree,
    _slugify,
)


def test_recovery_aborts_when_worker_pid_alive(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-live-worker"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name != "nt"),
    )
    try:
        start_time = get_process_start_time(process.pid)
        assert start_time is not None

        recovery_record = {
            "branch_name": branch_name,
            "status": "dispatched",
            "worker_pid": process.pid,
            "worker_process_start_time": start_time,
        }

        with pytest.raises(LiveWorkerRedispatchError) as exc_info:
            create_worktree(repo_root, branch_name, base_ref="HEAD", recovery=recovery_record)

        assert exc_info.value.probe_result == "pid_alive"
        assert exc_info.value.pid == process.pid
        assert info1.path.exists()
        assert branch_name in _git(repo_root, "branch", "--list").stdout
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_recovery_aborts_on_sessions_db_activity(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-db-activity"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"
    now = datetime.now(UTC).isoformat()
    make_sessions_db(
        db_path,
        session_id="session-1",
        working_directory=str(worktree_path),
        created_at=now,
        rows=[{"role": "tool", "content": "tool result", "created_at": now}],
    )

    logs_dir = db_path.parent / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stale_log = logs_dir / "devin_test_999999.log"
    stale_log.write_text("old log\n", encoding="utf-8")
    stale_time = (datetime.now(UTC) - timedelta(hours=2)).timestamp()
    os.utime(stale_log, (stale_time, stale_time))

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "sessions_db_activity"
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_aborts_on_sessions_db_schema_error_other_source_silent(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-db-schema-error"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (working_directory TEXT, created_at TEXT)")
    conn.commit()
    conn.close()

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": None,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "probe_error"
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_aborts_when_all_sources_errored(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-all-sources-errored"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "missing-sessions.db"

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": None,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "probe_error"
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_aborts_on_fresh_per_pid_log_despite_sessions_db_error(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-per-pid-log-fresh-db-error"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "missing-sessions.db"

    logs_dir = db_path.parent / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    fresh_log = logs_dir / "devin_test_999999.log"
    fresh_log.write_text("fresh activity\n", encoding="utf-8")

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "devin_per_pid_log_activity"
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_aborts_on_fresh_per_pid_log_when_sessions_db_confirmed_stale(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-per-pid-log-only-fresh"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"
    stale_iso = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    make_sessions_db(
        db_path,
        session_id="session-1",
        working_directory=str(worktree_path),
        created_at=stale_iso,
        rows=[{"role": "tool", "content": "tool result", "created_at": stale_iso}],
    )

    logs_dir = db_path.parent / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    fresh_log = logs_dir / "devin_test_999999.log"
    fresh_log.write_text("fresh activity\n", encoding="utf-8")

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
        "started_at": stale_iso,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "devin_per_pid_log_activity"
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_increments_deferral_count_for_permanent_no_match(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-permanent-no-match"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT, working_directory TEXT, created_at TEXT)")
    conn.commit()
    conn.close()

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=3),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": None,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "probe_error"
    assert exc_info.value.inconclusive_probe_deferred_count == 1
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_allows_permanent_no_match_after_deferral_cap(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-permanent-no-match-capped"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT, working_directory TEXT, created_at TEXT)")
    conn.commit()
    conn.close()

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=2),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": None,
        "worker_process_start_time": 0.0,
        "started_at": now,
        "inconclusive_probe_deferred_count": 2,
    }

    result = create_worktree(
        repo_root,
        branch_name,
        base_ref="HEAD",
        recovery=recovery_record,
        config=config,
    )

    assert isinstance(result, WorktreeInfo)
    assert worktree_path.exists()
    assert branch_name in _git(repo_root, "branch", "--list").stdout


def test_recovery_allows_reset_when_worker_pid_dead_and_probe_inconclusive(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-dead-pid-inconclusive"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sessions (id TEXT, working_directory TEXT, created_at TEXT)")
    conn.commit()
    conn.close()

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=3),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    result = create_worktree(
        repo_root,
        branch_name,
        base_ref="HEAD",
        recovery=recovery_record,
        config=config,
    )

    assert isinstance(result, WorktreeInfo)
    assert worktree_path.exists()
    assert branch_name in _git(repo_root, "branch", "--list").stdout


def test_recovery_aborts_on_transient_probe_error_despite_dead_pid(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-dead-pid-transient-probe"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    db_path = tmp_path / "sessions.db"
    db_path.write_bytes(b"this is not a sqlite database")

    now = datetime.now(UTC).isoformat()
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=3),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
        "started_at": now,
    }

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch_name,
            base_ref="HEAD",
            recovery=recovery_record,
            config=config,
        )

    assert exc_info.value.probe_result == "probe_error"
    assert exc_info.value.inconclusive_probe_deferred_count == 1
    assert not worktree_path.exists()
    assert branch_name not in _git(repo_root, "branch", "--list").stdout


def test_recovery_proceeds_when_no_source_errored_and_pid_dead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work.post_mortem import ActivitySource, RealActivityProbe

    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-no-source-errored-dead-pid"
    worktree_path = _default_worktrees_dir(repo_root) / _slugify(branch_name)

    stale = datetime.now(UTC) - timedelta(hours=2)
    probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=stale,
                staleness_seconds=7200.0,
                error=None,
            ),
            ActivitySource(
                name="devin_per_pid_log",
                timestamp=stale,
                staleness_seconds=7200.0,
                error=None,
            ),
        )
    )

    monkeypatch.setattr(worktree_module, "real_activity_for_worker", lambda *a, **k: probe)

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "unused.db")),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=3),
    )

    recovery_record = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
        "started_at": datetime.now(UTC).isoformat(),
    }

    result = create_worktree(
        repo_root,
        branch_name,
        base_ref="HEAD",
        recovery=recovery_record,
        config=config,
    )

    assert isinstance(result, WorktreeInfo)
    assert worktree_path.exists()
    assert branch_name in _git(repo_root, "branch", "--list").stdout
