from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

import charlie_work.instrumentation as _instrumentation
from charlie_work.instrumentation import (
    _db_key,
    close_db,
    log_event,
    read_event_log,
    record_loop_pass,
)


@pytest.fixture(autouse=True)
def _close_db_after_test(tmp_path: Path) -> None:
    yield
    close_db(tmp_path / "state.json")
    close_db(tmp_path / "a" / "state.json")
    close_db(tmp_path / "b" / "state.json")


def _counting_resolve(monkeypatch) -> dict[str, int]:
    real_resolve = Path.resolve
    resolve_calls: dict[str, int] = {"count": 0}

    def counting_resolve(path: Path, *args: object, **kwargs: object) -> object:
        resolve_calls["count"] += 1
        return real_resolve(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    return resolve_calls


def test_log_event_and_record_loop_pass_write_through_memoized_key(
    tmp_path: Path, monkeypatch
) -> None:
    state_path = tmp_path / "state.json"
    _instrumentation._resolved_db_keys.pop(str(state_path), None)

    resolve_calls = _counting_resolve(monkeypatch)

    log_event(state_path, "memo_test", {"n": 1}, repo="test-repo")
    log_event(state_path, "memo_test", {"n": 2}, repo="test-repo")
    record_loop_pass(
        state_path,
        "cid-memo",
        datetime.now(UTC).isoformat(),
    )

    assert resolve_calls["count"] == 1


def test_db_key_relative_state_path_tracks_cwd_change(tmp_path: Path, monkeypatch) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    state_rel = Path("state.json")
    expected_a = str((dir_a / "events.db").resolve())
    expected_b = str((dir_b / "events.db").resolve())

    monkeypatch.chdir(dir_a)
    key_a = _db_key(state_rel)
    assert key_a == expected_a

    monkeypatch.chdir(dir_b)
    key_b = _db_key(state_rel)
    assert key_b == expected_b
    assert key_b != key_a

    log_event(state_rel, "cwd_b", {"where": "b"})
    assert [e["kind"] for e in read_event_log(state_rel)] == ["cwd_b"]
    monkeypatch.chdir(dir_a)
    assert read_event_log(state_rel) == []

    monkeypatch.chdir(dir_b)
    close_db(state_rel)
    assert key_b not in _instrumentation._db_connections
    assert key_a in _instrumentation._db_connections

    thread_conn_a = _instrumentation._db_connections[key_a]

    resolve_calls = _counting_resolve(monkeypatch)
    assert _db_key(state_rel) == key_b
    assert resolve_calls["count"] == 1

    monkeypatch.chdir(dir_a)
    resolve_calls = _counting_resolve(monkeypatch)
    assert _db_key(state_rel) == key_a
    assert resolve_calls["count"] == 0
    assert _instrumentation._db_connections[key_a] is thread_conn_a
    assert key_b not in _instrumentation._db_locks
