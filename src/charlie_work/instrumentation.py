from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Generator, Mapping

from .event_cursor import max_event_id  # noqa: F401  (deliberate re-export)

logger = logging.getLogger(__name__)

_correlation_local = threading.local()

_db_locks: dict[str, threading.Lock] = {}
_db_connections: dict[str, sqlite3.Connection] = {}
_db_init_lock = threading.Lock()
_resolved_db_keys: dict[str, str] = {}

_unknown_kind_warned: set[str] = set()

_unreadable_payload_warned: set[str] = set()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT    NOT NULL,
    kind            TEXT    NOT NULL,
    payload         TEXT    NOT NULL,
    repo            TEXT,
    correlation_id  TEXT,
    pr_number       INTEGER,
    issue_number    INTEGER,
    level           TEXT DEFAULT 'info'
);

CREATE INDEX IF NOT EXISTS idx_events_correlation_id ON events(correlation_id);
CREATE INDEX IF NOT EXISTS idx_events_kind           ON events(kind);
CREATE INDEX IF NOT EXISTS idx_events_ts             ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_pr             ON events(pr_number);
CREATE INDEX IF NOT EXISTS idx_events_issue          ON events(issue_number);

CREATE TABLE IF NOT EXISTS loop_passes (
    correlation_id  TEXT PRIMARY KEY,
    started_at      TEXT    NOT NULL,
    completed_at    TEXT,
    ok              INTEGER,
    elapsed_seconds REAL,
    error_count     INTEGER DEFAULT 0,
    merge_count     INTEGER DEFAULT 0,
    review_count    INTEGER DEFAULT 0,
    sink_population INTEGER DEFAULT 0,
    sink_arrivals   INTEGER DEFAULT 0,
    sink_clears     INTEGER DEFAULT 0
);
"""

_EVENT_LEVELS_DIR = Path(__file__).parent / "event_levels"

_LEVEL_SUFFIX = ".level"
_LEVEL_VALUES = frozenset({"info", "warning", "error"})
_KIND_NAME = re.compile(r"[a-z0-9_]+")


class LevelRegistryError(ValueError): ...


def _parse_level_entry(text: str, *, name: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0] not in _LEVEL_VALUES:
        raise LevelRegistryError(
            f"malformed level entry {name!r}: first line must be one of {sorted(_LEVEL_VALUES)}"
        )
    for line in lines[1:]:
        if line and not line.startswith("#"):
            raise LevelRegistryError(
                f"malformed level entry {name!r}: line {line!r} is neither blank nor a '#' comment"
            )
    return lines[0]


def _load_level_registry(directory: Path) -> dict[str, str]:
    if not directory.is_dir():
        raise LevelRegistryError(f"event-level directory not found: {directory}")
    levels: dict[str, str] = {}
    for entry in sorted(directory.iterdir()):
        if not entry.is_file() or not entry.name.endswith(_LEVEL_SUFFIX):
            raise LevelRegistryError(
                f"unexpected entry {entry.name!r} in level registry {directory}: "
                f"entries must be <kind>{_LEVEL_SUFFIX} files"
            )
        kind = entry.name[: -len(_LEVEL_SUFFIX)]
        if not _KIND_NAME.fullmatch(kind):
            raise LevelRegistryError(
                f"invalid event-kind name {kind!r} in {directory}: "
                "kinds are lowercase snake_case ([a-z0-9_]+)"
            )
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LevelRegistryError(
                f"unreadable level entry {entry.name!r} in {directory}: {exc}"
            ) from exc
        levels[kind] = _parse_level_entry(text, name=entry.name)
    return levels


try:
    _LEVEL_BY_KIND: Mapping[str, str] = MappingProxyType(_load_level_registry(_EVENT_LEVELS_DIR))
except (LevelRegistryError, OSError) as exc:
    logger.error(
        "event-level registry at %s failed to load (%s); all kinds will classify as 'info'",
        _EVENT_LEVELS_DIR,
        exc,
    )
    _LEVEL_BY_KIND = MappingProxyType({})

_ERROR_KINDS = frozenset({k for k, v in _LEVEL_BY_KIND.items() if v == "error"})
_WARNING_KINDS = frozenset({k for k, v in _LEVEL_BY_KIND.items() if v == "warning"})

from charlie_work.event_kinds import EXPECTED_OPERATIONAL_KINDS  # noqa: E402,F401


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def current_correlation_id() -> str | None:
    return getattr(_correlation_local, "correlation_id", None)


def _set_correlation_id(cid: str | None) -> None:
    _correlation_local.correlation_id = cid


@contextmanager
def correlation_context(correlation_id: str | None = None) -> Generator[str, None, None]:
    cid = correlation_id or uuid.uuid4().hex[:12]
    prev = getattr(_correlation_local, "correlation_id", None)
    _set_correlation_id(cid)
    try:
        yield cid
    finally:
        _set_correlation_id(prev)


def _db_path(state_path: Path) -> Path:
    return state_path.parent / "events.db"


def _db_memo_key(state_path: Path) -> str:
    return os.path.abspath(str(state_path))


def _db_key(state_path: Path) -> str:
    key_input = _db_memo_key(state_path)
    cached = _resolved_db_keys.get(key_input)
    if cached is None:
        cached = str(_db_path(state_path).resolve())
        _resolved_db_keys[key_input] = cached
    return cached


def _jsonl_path(state_path: Path) -> Path:
    return state_path.parent / "events.jsonl"


def has_level_entry(kind: str) -> bool:
    return kind in _LEVEL_BY_KIND


def _classify_level(kind: str) -> str:
    if kind in _LEVEL_BY_KIND:
        return _LEVEL_BY_KIND[kind]
    if kind.endswith("_sweep"):
        base = kind[: -len("_sweep")]
        if base in _LEVEL_BY_KIND:
            return _LEVEL_BY_KIND[base]
    return "info"


_PR_PLURAL_KEYS: tuple[str, ...] = ("pr_numbers", "prs", "launched", "failed")
_ISSUE_PLURAL_KEYS: tuple[str, ...] = ("issue_numbers", "issues")


def _first_number_from_list(value: Any) -> int | None:
    if not isinstance(value, list):
        return None
    for item in value:
        if isinstance(item, bool):
            continue
        if isinstance(item, (int, float)) and item == item:
            return int(item)
    return None


def _extract_payload_refs(payload: dict[str, Any]) -> tuple[int | None, int | None]:
    pr_number = payload.get("pr_number")
    if pr_number is None:
        pr_number = payload.get("pr")
    if pr_number is None:
        for key in _PR_PLURAL_KEYS:
            candidate = _first_number_from_list(payload.get(key))
            if candidate is not None:
                pr_number = candidate
                break
    issue_number = payload.get("issue_number")
    if issue_number is None:
        issue_number = payload.get("issue")
    if issue_number is None:
        for key in _ISSUE_PLURAL_KEYS:
            candidate = _first_number_from_list(payload.get(key))
            if candidate is not None:
                issue_number = candidate
                break
    return (
        int(pr_number) if isinstance(pr_number, (int, float)) and pr_number == pr_number else None,
        int(issue_number)
        if isinstance(issue_number, (int, float)) and issue_number == issue_number
        else None,
    )


def _migrate_jsonl(db_conn: sqlite3.Connection, jsonl: Path) -> int:
    if not jsonl.exists():
        return 0
    inserted = 0
    try:
        with open(jsonl, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = record.get("payload", {})
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except json.JSONDecodeError:
                        payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                pr_num, issue_num = _extract_payload_refs(payload)
                ts = record.get("ts", _now_iso())
                kind = record.get("kind", "unknown")
                payload_json = json.dumps(payload, sort_keys=True, default=str)
                repo_val = record.get("repo")
                cid_val = record.get("correlation_id")
                cursor = db_conn.execute(
                    """INSERT INTO events
                       (ts, kind, payload, repo, correlation_id, pr_number, issue_number, level)
                       SELECT ?, ?, ?, ?, ?, ?, ?, ?
                       WHERE NOT EXISTS (
                           SELECT 1 FROM events
                           WHERE ts = ? AND kind = ? AND payload = ?
                             AND repo IS ?
                             AND correlation_id IS ?
                             AND pr_number IS ?
                             AND issue_number IS ?
                       )""",
                    (
                        ts,
                        kind,
                        payload_json,
                        repo_val,
                        cid_val,
                        pr_num,
                        issue_num,
                        _classify_level(kind),
                        ts,
                        kind,
                        payload_json,
                        repo_val,
                        cid_val,
                        pr_num,
                        issue_num,
                    ),
                )
                if cursor.rowcount > 0:
                    inserted += 1
        db_conn.commit()
    except OSError as exc:
        logger.warning("Failed to migrate events.jsonl at %s: %s", jsonl, exc)
        return inserted
    migrated_path = jsonl.with_suffix(jsonl.suffix + ".migrated")
    try:
        jsonl.replace(migrated_path)
    except OSError as exc:
        logger.warning("Failed to rename events.jsonl to %s: %s", migrated_path, exc)
    if inserted:
        logger.info("Migrated %d events from events.jsonl to events.db", inserted)
    return inserted


def _dedupe_events(db_conn: sqlite3.Connection) -> int:
    cursor = db_conn.execute(
        """DELETE FROM events
           WHERE id NOT IN (
               SELECT MIN(id) FROM events
               GROUP BY ts, kind, payload, repo, correlation_id, pr_number, issue_number
           )"""
    )
    deleted = cursor.rowcount
    db_conn.commit()
    if deleted:
        logger.info("Deduplicated %d duplicate event rows from events.db", deleted)
    return deleted


def _add_sink_metric_columns(db_conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in db_conn.execute("PRAGMA table_info(loop_passes)")}
    if "sink_population" not in existing:
        db_conn.execute("ALTER TABLE loop_passes ADD COLUMN sink_population INTEGER DEFAULT 0")
    if "sink_arrivals" not in existing:
        db_conn.execute("ALTER TABLE loop_passes ADD COLUMN sink_arrivals INTEGER DEFAULT 0")
    if "sink_clears" not in existing:
        db_conn.execute("ALTER TABLE loop_passes ADD COLUMN sink_clears INTEGER DEFAULT 0")
    db_conn.commit()


def _run_db_migrations(db_conn: sqlite3.Connection) -> None:
    cursor = db_conn.execute("PRAGMA user_version")
    version = cursor.fetchone()[0]
    if version < 1:
        _dedupe_events(db_conn)
        db_conn.execute("PRAGMA user_version = 1")
    if version < 2:
        _add_sink_metric_columns(db_conn)
        db_conn.execute("PRAGMA user_version = 2")


def _get_db(state_path: Path) -> sqlite3.Connection | None:
    db_path = _db_path(state_path)
    key = _db_key(state_path)

    with _db_init_lock:
        if key not in _db_locks:
            _db_locks[key] = threading.Lock()
        if key in _db_connections:
            return _db_connections[key]

    lock = _db_locks[key]
    with lock:
        if key in _db_connections:
            return _db_connections[key]
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(db_path),
                check_same_thread=False,
                isolation_level=None,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA_SQL)

            _run_db_migrations(conn)

            jsonl = _jsonl_path(state_path)
            if jsonl.exists():
                _migrate_jsonl(conn, jsonl)

            with _db_init_lock:
                _db_connections[key] = conn
            return conn
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Failed to open event database at %s: %s", db_path, exc)
            return None


def log_event(
    state_path: Path,
    kind: str,
    payload: dict[str, Any],
    *,
    repo: str | None = None,
    correlation_id: str | None = None,
    level: str | None = None,
) -> None:
    cid = correlation_id or current_correlation_id()
    ts = _now_iso()
    payload_json = json.dumps(payload, sort_keys=True, default=str)
    pr_num, issue_num = _extract_payload_refs(payload)
    if level is None:
        level = _classify_level(kind)
        if kind not in _LEVEL_BY_KIND and not (
            kind.endswith("_sweep") and kind[: -len("_sweep")] in _LEVEL_BY_KIND
        ):
            if kind not in _unknown_kind_warned:
                _unknown_kind_warned.add(kind)
                logger.warning(
                    "Unknown event kind %r: defaulting to 'info'. "
                    "Register it in event_levels/ or pass level= explicitly.",
                    kind,
                )
    elif level not in ("info", "warning", "error"):
        logger.warning("Invalid level %r for kind %r; using registry/default", level, kind)
        level = _classify_level(kind)

    conn = _get_db(state_path)
    if conn is None:
        return

    key = _db_key(state_path)
    lock = _db_locks.get(key)
    if lock is None:
        return
    try:
        with lock:
            conn.execute(
                """INSERT INTO events
                   (ts, kind, payload, repo, correlation_id, pr_number, issue_number, level)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (ts, kind, payload_json, repo, cid, pr_num, issue_num, level),
            )
    except sqlite3.Error as exc:
        logger.warning("Failed to write event to %s: %s", _db_path(state_path), exc)


def record_loop_pass(
    state_path: Path,
    correlation_id: str,
    started_at: str,
    completed_at: str | None = None,
    *,
    ok: bool | None = None,
    elapsed_seconds: float | None = None,
    error_count: int = 0,
    merge_count: int = 0,
    review_count: int = 0,
    sink_population: int = 0,
    sink_arrivals: int = 0,
    sink_clears: int = 0,
) -> None:
    conn = _get_db(state_path)
    if conn is None:
        return
    key = _db_key(state_path)
    lock = _db_locks.get(key)
    if lock is None:
        return
    try:
        with lock:
            if completed_at is None:
                conn.execute(
                    """INSERT OR IGNORE INTO loop_passes
                       (correlation_id, started_at, completed_at, ok,
                        elapsed_seconds, error_count, merge_count, review_count,
                        sink_population, sink_arrivals, sink_clears)
                       VALUES (?, ?, NULL, NULL, NULL, 0, 0, 0, 0, 0, 0)""",
                    (correlation_id, started_at),
                )
            else:
                conn.execute(
                    """UPDATE loop_passes
                       SET completed_at = ?, ok = ?, elapsed_seconds = ?,
                           error_count = ?, merge_count = ?, review_count = ?,
                           sink_population = ?, sink_arrivals = ?, sink_clears = ?
                       WHERE correlation_id = ?""",
                    (
                        completed_at,
                        1 if ok else 0,
                        elapsed_seconds,
                        error_count,
                        merge_count,
                        review_count,
                        sink_population,
                        sink_arrivals,
                        sink_clears,
                        correlation_id,
                    ),
                )
    except sqlite3.Error as exc:
        logger.warning("Failed to record loop pass: %s", exc)


def _warn_unreadable_payload(kind: Any, ts: Any, raw_payload: Any) -> None:
    key = f"{kind}|{raw_payload!r}"
    if key in _unreadable_payload_warned:
        return
    _unreadable_payload_warned.add(key)
    logger.warning(
        "events.db event row (kind=%s, ts=%s) has an unreadable payload; coercing to {}: %r",
        kind,
        ts,
        raw_payload if raw_payload is None else str(raw_payload)[:200],
    )


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    raw_payload = row["payload"]
    try:
        payload: Any = json.loads(raw_payload)
    except (TypeError, json.JSONDecodeError):
        payload = None
    if not isinstance(payload, dict):
        _warn_unreadable_payload(row["kind"], row["ts"], raw_payload)
        payload = {}
    return {
        "id": row["id"],
        "ts": row["ts"],
        "kind": row["kind"],
        "payload": payload,
        "repo": row["repo"],
        "correlation_id": row["correlation_id"],
        "pr_number": row["pr_number"],
        "issue_number": row["issue_number"],
        "level": row["level"],
    }


def read_event_log(state_path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    conn = _get_db(state_path)
    if conn is None:
        return []
    try:
        if limit is not None:
            cursor = conn.execute(
                """SELECT * FROM (
                       SELECT * FROM events ORDER BY id DESC LIMIT ?
                   ) ORDER BY id ASC""",
                (limit,),
            )
        else:
            cursor = conn.execute("SELECT * FROM events ORDER BY id ASC")
        return [_row_to_event(row) for row in cursor.fetchall()]
    except (sqlite3.Error, IndexError) as exc:
        logger.warning("Failed to read event log: %s", exc)
        return []


def events_by_correlation_id(state_path: Path, correlation_id: str) -> list[dict[str, Any]]:
    conn = _get_db(state_path)
    if conn is None:
        return []
    try:
        cursor = conn.execute(
            "SELECT * FROM events WHERE correlation_id = ? ORDER BY id ASC",
            (correlation_id,),
        )
        return [_row_to_event(row) for row in cursor.fetchall()]
    except (sqlite3.Error, IndexError) as exc:
        logger.warning("Failed to query events by correlation ID: %s", exc)
        return []


def query_events(
    state_path: Path,
    *,
    kind: str | None = None,
    correlation_id: str | None = None,
    pr_number: int | None = None,
    issue_number: int | None = None,
    repo: str | None = None,
    level: str | None = None,
    since: str | None = None,
    until: str | None = None,
    after_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    conn = _get_db(state_path)
    if conn is None:
        return []
    conditions: list[str] = []
    params: list[Any] = []
    if kind is not None:
        conditions.append("kind = ?")
        params.append(kind)
    if correlation_id is not None:
        conditions.append("correlation_id = ?")
        params.append(correlation_id)
    if pr_number is not None:
        conditions.append("pr_number = ?")
        params.append(pr_number)
    if issue_number is not None:
        conditions.append("issue_number = ?")
        params.append(issue_number)
    if repo is not None:
        conditions.append("repo = ?")
        params.append(repo)
    if level is not None:
        conditions.append("level = ?")
        params.append(level)
    if since is not None:
        conditions.append("ts >= ?")
        params.append(since)
    if until is not None:
        conditions.append("ts <= ?")
        params.append(until)
    if after_id is not None:
        conditions.append("id > ?")
        params.append(after_id)

    where_clause = " AND ".join(conditions) if conditions else "1=1"
    if limit is not None and after_id is not None:
        sql = f"SELECT * FROM events WHERE {where_clause} ORDER BY id ASC LIMIT ?"
        params.append(limit)
    elif limit is not None:
        sql = f"SELECT * FROM (SELECT * FROM events WHERE {where_clause} ORDER BY id DESC LIMIT ?) ORDER BY id ASC"
        params.append(limit)
    else:
        sql = f"SELECT * FROM events WHERE {where_clause} ORDER BY id ASC"

    try:
        cursor = conn.execute(sql, params)
        return [_row_to_event(row) for row in cursor.fetchall()]
    except (sqlite3.Error, IndexError) as exc:
        logger.warning("Failed to query events: %s", exc)
        return []


def event_counts_by_kind(state_path: Path, *, since: str | None = None) -> dict[str, int]:
    conn = _get_db(state_path)
    if conn is None:
        return {}
    try:
        if since is not None:
            cursor = conn.execute(
                "SELECT kind, COUNT(*) FROM events WHERE ts >= ? GROUP BY kind ORDER BY COUNT(*) DESC",
                (since,),
            )
        else:
            cursor = conn.execute(
                "SELECT kind, COUNT(*) FROM events GROUP BY kind ORDER BY COUNT(*) DESC"
            )
        return {row[0]: row[1] for row in cursor.fetchall()}
    except sqlite3.Error as exc:
        logger.warning("Failed to get event counts: %s", exc)
        return {}


def close_db(state_path: Path) -> None:
    key = _db_key(state_path)
    with _db_init_lock:
        lock = _db_locks.get(key)
        conn = _db_connections.pop(key, None)
    _resolved_db_keys.pop(_db_memo_key(state_path), None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    if lock is not None:
        with _db_init_lock:
            _db_locks.pop(key, None)


from ci_fleet.observability import set_event_query, set_event_sink  # noqa: E402
from ci_fleet.provenance import set_provenance_anchor  # noqa: E402

from charlie_work.ci_fleet_anchor import declared_ci_fleet_root  # noqa: E402
from charlie_work.ci_fleet_env_strip import fleet_provider_key_names  # noqa: E402

set_event_sink(log_event)
set_event_query(query_events)
set_provenance_anchor(declared_ci_fleet_root)

try:
    from ci_fleet.env_strip import set_env_strip_source
except ImportError:
    logger.warning(
        "the installed ci-fleet has no env_strip module (it needs >=0.8.3): listeners "
        "launched from this process keep provider API keys until it is synced and "
        "this process restarts"
    )
else:
    set_env_strip_source(fleet_provider_key_names)
