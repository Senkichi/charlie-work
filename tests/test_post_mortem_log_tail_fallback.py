from __future__ import annotations

import json
from pathlib import Path

from _post_mortem_fixtures import (
    _NOW,
    _build_sessions_db,
    _config_with_db,
)

from charlie_work.post_mortem import (
    classify_and_record,
    read_post_mortem,
)
from charlie_work.worker import WorkerView


def test_classify_and_record_log_tail_fallback_detects_worker_blocked_when_db_unavailable(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="C:/repo/.var/worktrees/issue-999-different",
        nodes=[("tool", json.dumps({"tool": "bash"}), "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)

    log_path = tmp_path / "issue-42.log"
    log_path.write_text("Error: A tool was rejected by the user.\n", encoding="utf-8")
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=42,
        repo_key="",
        pid=None,
        started_at="2026-07-11T11:55:00+00:00",
        process_start_time=None,
        log_path=str(log_path),
        worktree_path="C:/repo/.var/worktrees/issue-42",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result == "worker_blocked"

    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is False


def test_classify_and_record_log_tail_fallback_writes_failure_kind_to_devin_sidecar(
    tmp_path: Path,
) -> None:
    from charlie_work.devin_shell import SessionRecord, _sidecar_path, _write_json

    config = _config_with_db(tmp_path / "does-not-exist" / "sessions.db")

    log_path = tmp_path / "issue-42.log"
    log_path.write_text("Error: A tool was rejected by the user.\n", encoding="utf-8")
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=42,
        repo_key="",
        pid=None,
        started_at="2026-07-11T11:55:00+00:00",
        process_start_time=None,
        log_path=str(log_path),
        worktree_path="C:/repo/.var/worktrees/issue-42",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True)

    sidecar = SessionRecord(
        issue_number=worker.issue_number,
        branch="agent/issue-42",
        worktree_path=worker.worktree_path,
        prompt_path="",
        command=(),
        pid=None,
        started_at=worker.started_at,
        log_path=worker.log_path,
    )
    _write_json(_sidecar_path(sessions_dir, worker.issue_number), sidecar.to_dict())

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)
    assert result == "worker_blocked"

    with _sidecar_path(sessions_dir, worker.issue_number).open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["failure_kind"] == "worker_blocked"
    assert "throttled_until" not in payload


def test_classify_and_record_log_tail_fallback_ignores_genuine_rate_limit_tail(
    tmp_path: Path,
) -> None:
    config = _config_with_db(tmp_path / "does-not-exist" / "sessions.db")

    log_path = tmp_path / "issue-42.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=42,
        repo_key="",
        pid=None,
        started_at="2026-07-11T11:55:00+00:00",
        process_start_time=None,
        log_path=str(log_path),
        worktree_path="C:/repo/.var/worktrees/issue-42",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None


def test_classify_and_record_log_tail_fallback_unknown_tail_returns_none(
    tmp_path: Path,
) -> None:
    config = _config_with_db(tmp_path / "does-not-exist" / "sessions.db")

    log_path = tmp_path / "issue-42.log"
    log_path.write_text("Error: something completely unrelated went wrong\n", encoding="utf-8")
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=42,
        repo_key="",
        pid=None,
        started_at="2026-07-11T11:55:00+00:00",
        process_start_time=None,
        log_path=str(log_path),
        worktree_path="C:/repo/.var/worktrees/issue-42",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None


def test_classify_and_record_log_tail_fallback_skipped_when_disabled(tmp_path: Path) -> None:
    config = _config_with_db(tmp_path / "does-not-exist" / "sessions.db", enabled=False)

    log_path = tmp_path / "issue-42.log"
    log_path.write_text("Error: A tool was rejected by the user.\n", encoding="utf-8")
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=42,
        repo_key="",
        pid=None,
        started_at="2026-07-11T11:55:00+00:00",
        process_start_time=None,
        log_path=str(log_path),
        worktree_path="C:/repo/.var/worktrees/issue-42",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    assert read_post_mortem(sessions_dir, worker.issue_number) is None
