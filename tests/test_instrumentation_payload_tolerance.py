from __future__ import annotations

import json
from pathlib import Path

import pytest

from charlie_work.instrumentation import (
    close_db,
    events_by_correlation_id,
    query_events,
    read_event_log,
)


@pytest.fixture(autouse=True)
def _close_db_after_test(tmp_path: Path) -> None:
    yield
    close_db(tmp_path / "state.json")


def _make_legacy_events_db(state_path: Path, rows: list[tuple[str, str, object]]) -> None:
    import sqlite3

    db_path = state_path.parent / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, kind TEXT, payload TEXT,
            repo TEXT, correlation_id TEXT, pr_number INTEGER,
            issue_number INTEGER, level TEXT DEFAULT 'info'
        );
        """
    )
    for ts, kind, payload in rows:
        conn.execute(
            "INSERT INTO events (ts, kind, payload) VALUES (?, ?, ?)",
            (ts, kind, payload),
        )
    conn.commit()
    conn.close()


def test_read_event_log_tolerates_null_payload(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _make_legacy_events_db(
        state_path,
        [
            ("2025-01-01T00:00:00Z", "loop_started", None),
            ("2025-01-01T00:01:00Z", "dispatch", json.dumps({"issue": 7})),
        ],
    )

    events = read_event_log(state_path)
    assert [e["kind"] for e in events] == ["loop_started", "dispatch"]
    assert events[0]["payload"] == {}
    assert events[0]["ts"] == "2025-01-01T00:00:00Z"
    assert events[1]["payload"] == {"issue": 7}


def test_query_events_tolerates_null_payload(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _make_legacy_events_db(state_path, [("2025-01-01T00:00:00Z", "loop_started", None)])

    events = query_events(state_path, kind="loop_started")
    assert len(events) == 1
    assert events[0]["payload"] == {}


def test_events_by_correlation_id_tolerates_null_payload(tmp_path: Path) -> None:
    import sqlite3

    state_path = tmp_path / "state.json"
    _make_legacy_events_db(state_path, [("2025-01-01T00:00:00Z", "loop_started", None)])
    conn = sqlite3.connect(str(state_path.parent / "events.db"))
    conn.execute("UPDATE events SET correlation_id = 'pass-1'")
    conn.commit()
    conn.close()

    events = events_by_correlation_id(state_path, "pass-1")
    assert len(events) == 1
    assert events[0]["payload"] == {}


def test_query_events_tolerates_malformed_payload_text(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _make_legacy_events_db(state_path, [("2025-01-01T00:00:00Z", "dispatch", "not json {")])

    events = query_events(state_path)
    assert len(events) == 1
    assert events[0]["payload"] == {}


def test_query_events_tolerates_nondict_payload(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _make_legacy_events_db(
        state_path,
        [
            ("2025-01-01T00:00:00Z", "dispatch", "42"),
            ("2025-01-01T00:01:00Z", "dispatch", "[1, 2]"),
        ],
    )

    events = query_events(state_path, kind="dispatch")
    assert [e["payload"] for e in events] == [{}, {}]


def test_query_events_tolerates_missing_columns(tmp_path: Path) -> None:
    import sqlite3

    state_path = tmp_path / "state.json"
    db_path = state_path.parent / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE events (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               ts TEXT, kind TEXT, payload TEXT,
               repo TEXT, correlation_id TEXT, pr_number INTEGER,
               issue_number INTEGER
           )"""
    )
    conn.execute(
        "INSERT INTO events (ts, kind, payload) VALUES ('2025-01-01T00:00:00Z', 'dispatch', '{}')"
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    assert query_events(state_path) == []
    assert read_event_log(state_path) == []
    assert events_by_correlation_id(state_path, "pass-1") == []
