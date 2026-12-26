from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _post_mortem_fixtures import (
    _NOW,
    _build_sessions_db,
    _config_with_db,
    _make_worker,
)

from charlie_work.post_mortem import (
    _cleanup_temp_copy,
    _open_readonly,
    _reclaim_stale_temp_copies,
    classify_and_record,
    read_post_mortem,
)


def test_classify_and_record_locked_db_falls_back_to_temp_copy(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        nodes=[("tool", json.dumps({"tool": "bash"}), "2026-07-11T11:57:00")],
    )

    monkeypatch.setattr("charlie_work.post_mortem.tempfile.gettempdir", lambda: str(tmp_path))

    locker = sqlite3.connect(db_path, timeout=1)
    locker.execute("BEGIN EXCLUSIVE")

    try:
        config = _config_with_db(db_path)
        worker = _make_worker()
        sessions_dir = tmp_path / "sessions"

        classify_and_record(sessions_dir, config, worker, now=_NOW)

        record = read_post_mortem(sessions_dir, worker.issue_number)
        assert record is not None
        assert record.matched is True or record.extraction_error is not None
    finally:
        locker.rollback()
        locker.close()


def test_open_readonly_refuses_oversized_temp_copy(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        nodes=[("tool", json.dumps({"tool": "bash"}), "2026-07-11T11:57:00")],
    )
    db_size = db_path.stat().st_size

    monkeypatch.setattr("charlie_work.post_mortem.tempfile.gettempdir", lambda: str(tmp_path))

    real_connect = sqlite3.connect
    call_count = {"n": 0}

    def fake_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("charlie_work.post_mortem.sqlite3.connect", fake_connect)

    conn, temp_copy, error = _open_readonly(
        db_path,
        temp_copy_max_bytes=db_size - 1,
        reclaim_max_age_hours=999999,
    )

    assert conn is None
    assert temp_copy is None
    assert error is not None
    assert "limit" in error
    assert not list(tmp_path.glob("charlie-work-postmortem-*"))


def test_cleanup_temp_copy_removes_shm_wal_residue(tmp_path: Path) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="charlie-work-postmortem-", dir=str(tmp_path)))
    db_copy = tmp_dir / "sessions.db"
    db_copy.write_bytes(b"dummy")
    (tmp_dir / "sessions.db-shm").write_bytes(b"shm")
    (tmp_dir / "sessions.db-wal").write_bytes(b"wal")

    _cleanup_temp_copy(db_copy)

    assert not tmp_dir.exists()
    assert not db_copy.exists()


def test_reclaim_stale_temp_copies_removes_old_keeps_fresh(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("charlie_work.post_mortem.tempfile.gettempdir", lambda: str(tmp_path))

    old_dir = tmp_path / "charlie-work-postmortem-old"
    old_dir.mkdir()
    (old_dir / "sessions.db").write_bytes(b"x")
    old_time = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    os.utime(old_dir, (old_time, old_time))

    fresh_dir = tmp_path / "charlie-work-postmortem-fresh"
    fresh_dir.mkdir()
    (fresh_dir / "sessions.db").write_bytes(b"x")

    other_dir = tmp_path / "something-else"
    other_dir.mkdir()

    reclaimed = _reclaim_stale_temp_copies(max_age_hours=2)

    assert reclaimed == 1
    assert not old_dir.exists()
    assert fresh_dir.exists()
    assert other_dir.exists()


def test_cleanup_temp_copy_logs_when_rmtree_fails(tmp_path: Path, monkeypatch, caplog) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="charlie-work-postmortem-", dir=str(tmp_path)))
    db_copy = tmp_dir / "sessions.db"
    db_copy.write_bytes(b"x")

    monkeypatch.setattr("charlie_work.post_mortem.shutil.rmtree", lambda *a, **k: None)

    with caplog.at_level(logging.WARNING, logger="charlie_work.post_mortem"):
        _cleanup_temp_copy(db_copy)

    assert tmp_dir.exists()
    assert any("failed to clean up" in r.message for r in caplog.records)


def test_classify_and_record_oversized_db_records_size_error(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "sessions.db"
    _build_sessions_db(
        db_path,
        nodes=[("tool", json.dumps({"tool": "bash"}), "2026-07-11T11:57:00")],
    )
    db_size = db_path.stat().st_size

    monkeypatch.setattr("charlie_work.post_mortem.tempfile.gettempdir", lambda: str(tmp_path))

    real_connect = sqlite3.connect
    call_count = {"n": 0}

    def fake_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("charlie_work.post_mortem.sqlite3.connect", fake_connect)

    config = _config_with_db(db_path, temp_copy_max_bytes=db_size - 1)
    worker = _make_worker()
    sessions_dir = tmp_path / "sessions"

    result = classify_and_record(sessions_dir, config, worker, now=_NOW)

    assert result is None
    record = read_post_mortem(sessions_dir, worker.issue_number)
    assert record is not None
    assert record.matched is False
    assert record.extraction_error is not None
    assert "limit" in record.extraction_error
    assert not list(tmp_path.glob("charlie-work-postmortem-*"))
