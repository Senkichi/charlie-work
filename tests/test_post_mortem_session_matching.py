from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from _post_mortem_fixtures import (
    _NOW,
    _build_sessions_db,
    _config_with_db,
    _insert_session_row,
    _make_worker,
)

from charlie_work.post_mortem import (
    classify_and_record,
    read_post_mortem,
    real_activity_for_worker,
)


def test_find_matching_session_accepts_epoch_int_created_at(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    created_at_dt = datetime(2026, 7, 11, 11, 56, 0, tzinfo=UTC)
    _build_sessions_db(db_path, created_at=int(created_at_dt.timestamp()))
    config = _config_with_db(db_path)
    worker = _make_worker()
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.session_id == "sess-1"


def test_find_matching_session_accepts_naive_iso_string_created_at(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        created_at="2026-07-11T11:56:00",
        nodes=[],
    )
    config = _config_with_db(db_path)
    worker = _make_worker()
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.window_start_fallback is None


def test_find_matching_session_ignores_out_of_window_row_even_if_lexicographically_greater(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(db_path, created_at="2026-07-12T11:56:00", nodes=[])
    config = _config_with_db(db_path)
    worker = _make_worker()
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is False


def test_classify_and_record_unparseable_started_at_widens_fallback_window(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    session_created_at = _NOW.replace(hour=10)
    _build_sessions_db(
        db_path,
        created_at=session_created_at.strftime("%Y-%m-%dT%H:%M:%S"),
        nodes=[],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(started_at="not-a-timestamp")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.window_start_fallback == "unparseable_started_at"


def test_classify_and_record_unparseable_started_at_no_match_still_records_fallback(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="C:/repo/.var/worktrees/issue-999-different",
        nodes=[],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(started_at="not-a-timestamp")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is False
    assert record.window_start_fallback == "unparseable_started_at"


def test_classify_and_record_matches_worktree_with_forward_slash_separator(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="C:/repo/.var/worktrees/issue-42",
        nodes=[("tool", "Tool blocked: push rejected", "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result == "worker_blocked"
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.session_id == "sess-1"


def test_classify_and_record_matches_worktree_with_different_case(tmp_path: Path) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="c:/repo/.var/worktrees/issue-42",
        nodes=[("tool", "Tool blocked: push rejected", "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result == "worker_blocked"
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.session_id == "sess-1"


def test_classify_and_record_matches_worktree_with_trailing_separator(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="C:/repo/.var/worktrees/issue-42/",
        nodes=[("tool", "Tool blocked: push rejected", "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result == "worker_blocked"
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.session_id == "sess-1"


def test_classify_and_record_matches_worktree_with_msys_style_leading_slash(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="/c/repo/.var/worktrees/issue-42",
        nodes=[("tool", "Tool blocked: push rejected", "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result == "worker_blocked"
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.session_id == "sess-1"


def test_classify_and_record_normalized_match_outside_window_still_within_window_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="c:/repo/.var/worktrees/issue-42",
        created_at="2026-07-12T11:56:00",
        nodes=[],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is False
    assert record.extraction_error is not None
    assert "within the time window" in record.extraction_error


def test_classify_and_record_no_normalized_match_surfaces_distinct_directories(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="C:/repo/.var/worktrees/issue-999-different",
        nodes=[],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is False
    assert record.extraction_error is not None
    assert "sample distinct working_directory values" in record.extraction_error
    assert "C:/repo/.var/worktrees/issue-999-different" in record.extraction_error


def test_classify_and_record_multiple_normalized_sessions_returns_latest(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory="c:/repo/.var/worktrees/issue-42/",
        created_at="2026-07-11T11:54:00",
        nodes=[("tool", json.dumps({"tool": "bash"}), "2026-07-11T11:54:00")],
    )
    _insert_session_row(
        db_path,
        session_id="sess-2",
        working_directory="C:/repo/.var/worktrees/issue-42",
        created_at="2026-07-11T11:56:00",
        nodes=[("tool", "Tool blocked: push rejected", "2026-07-11T11:56:00")],
    )
    config = _config_with_db(db_path)
    worker = _make_worker(worktree_path=r"C:\repo\.var\worktrees\issue-42")
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result == "worker_blocked"
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is True
    assert record.session_id == "sess-2"
    assert record.failure_kind == "worker_blocked"


def test_find_matching_session_suffix_fallback_rejects_different_issue_slug(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory=(
            r"C:\Users\operator\AppData\Local\Temp\other-root"
            r"\worktrees\agent-issue-999-unrelated"
        ),
        nodes=[("assistant", "working", "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)
    now = datetime(2026, 7, 11, 12, 0, 0, tzinfo=UTC)

    probe = real_activity_for_worker(
        config.post_mortem,
        r"C:\Users\operator\repos\charlie-work\.var\charlie-work\worktrees\agent-issue-203-fix",
        "2026-07-11T11:55:00+00:00",
        12345,
        now,
    )

    assert probe.latest_timestamp is None
    db_source = next(s for s in probe.sources if s.name == "sessions.db")
    assert db_source.error is not None


def test_find_matching_session_suffix_fallback_requires_parent_segment_match(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        working_directory=(
            r"C:\Users\operator\AppData\Local\Temp\some-unrelated-tool-cache"
            r"\agent-issue-203-fix"
        ),
        nodes=[("assistant", "working", "2026-07-11T11:57:00")],
    )
    config = _config_with_db(db_path)
    now = datetime(2026, 7, 11, 12, 0, 0, tzinfo=UTC)

    probe = real_activity_for_worker(
        config.post_mortem,
        r"C:\Users\operator\repos\charlie-work\.var\charlie-work\worktrees\agent-issue-203-fix",
        "2026-07-11T11:55:00+00:00",
        12345,
        now,
    )

    assert probe.latest_timestamp is None
    db_source = next(s for s in probe.sources if s.name == "sessions.db")
    assert db_source.error is not None
