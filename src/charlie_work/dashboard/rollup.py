from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import layout
from . import sources as src
from .rollup_common import _int
from .rollup_derive import GLOBAL_ONLY_KINDS, HANDLERS, derive_event, is_classified
from .rollup_schema import (
    FLEET_SOURCE,
    LOOP_PASS_COLUMNS,
    ORCHESTRATOR_SOURCE,
    SCHEMA_VERSION,
    SOURCE_SCOPED_TABLES,
    WINDOWED_TABLES,
    schema_statements,
)

WINDOW = timedelta(hours=6)
_IGNORE_TABLES = frozenset({"job_observations"})
_STALE_RECONCILE = "terminal_state_stale"
log = logging.getLogger("charlie_work.dashboard")


@dataclass(frozen=True)
class RollupSources:
    db_path: Path
    fleet_events_db: Path
    repos: tuple[tuple[str, Path], ...]
    orchestrator_events_db: Path | None = None
    registry_error: str | None = None


@dataclass(frozen=True)
class SourceResult:
    source: str
    ingested: int
    rederived: int
    rebuilt: bool
    error: str | None = None
    unclassified: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class RollupResult:
    sources: tuple[SourceResult, ...]
    db_rebuilt: bool
    error: str | None = None
    registry_error: str | None = None

    @property
    def ingested(self) -> int:
        return sum(s.ingested for s in self.sources)

    @property
    def errors(self) -> tuple[str, ...]:
        found = [f"{s.source}: {s.error}" for s in self.sources if s.error]
        head = [e for e in (self.error, self.registry_error) if e]
        return tuple(head + found)


def rollup_sources(fleet_dir_override: str | None = None) -> RollupSources:
    repos, registry_error = src.load_repos(fleet_dir_override)
    fleet_db = src.fleet_sources(fleet_dir_override).events_db
    known = {
        os.path.normcase(str(db.resolve())) for db in (fleet_db, *(r.events_db for r in repos))
    }
    orchestrator_db = src.orchestrator_events_db(fleet_dir_override)
    if orchestrator_db is not None and os.path.normcase(str(orchestrator_db.resolve())) in known:
        orchestrator_db = None
    return RollupSources(
        db_path=layout.dashboard_db_path(override=fleet_dir_override),
        fleet_events_db=fleet_db,
        repos=tuple((r.key, r.events_db) for r in repos),
        orchestrator_events_db=orchestrator_db,
        registry_error=registry_error,
    )


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _user_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return [r[0] for r in rows]


def _open_dashboard_db(path: Path) -> tuple[sqlite3.Connection | None, bool, str | None]:
    if not path.parent.is_dir():
        return None, False, f"cannot open {path}: fleet directory does not exist"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(path, isolation_level=None, timeout=60)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            tables = _user_tables(conn)
            row = (
                conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if "meta" in tables
                else None
            )
            rebuilt = False
            if row is None or row[0] != str(SCHEMA_VERSION):
                rebuilt = bool(tables)
                for table in tables:
                    conn.execute(f'DROP TABLE "{table}"')
                for statement in schema_statements():
                    conn.execute(statement)
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return conn, rebuilt, None
    except (sqlite3.Error, OSError) as exc:
        if conn is not None:
            conn.close()
        return None, False, f"cannot open {path}: {exc}"


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    ev = dict(row)
    try:
        payload = json.loads(ev["payload"]) if ev["payload"] else {}
    except ValueError:
        payload = {}
    ev["payload"] = payload if isinstance(payload, dict) else {}
    return ev


def _insert(dst: sqlite3.Connection, table: str, cols: dict[str, Any]) -> None:
    verb = "INSERT OR IGNORE" if table in _IGNORE_TABLES else "INSERT OR REPLACE"
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    dst.execute(f"{verb} INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()))


def _copy_loop_passes(
    srcdb: sqlite3.Connection, dst: sqlite3.Connection, source: str, cutoff: str | None
) -> None:
    where, args = ("", ())
    if cutoff is not None:
        where, args = " WHERE started_at >= ? OR completed_at IS NULL", (cutoff,)
    cols = ", ".join(LOOP_PASS_COLUMNS)
    try:
        rows = srcdb.execute(f"SELECT {cols} FROM loop_passes{where}", args).fetchall()
    except sqlite3.OperationalError:
        return
    marks = ", ".join("?" for _ in range(len(LOOP_PASS_COLUMNS) + 1))
    for row in rows:
        dst.execute(
            f"INSERT OR REPLACE INTO loop_passes (source, {cols}) VALUES ({marks})",
            (source, *_typed_pass(tuple(row))),
        )


_PASS_INT_COLUMNS = frozenset(LOOP_PASS_COLUMNS) - {
    "correlation_id", "started_at", "completed_at", "elapsed_seconds"
}  # fmt: skip


def _typed_pass(row: tuple[Any, ...]) -> tuple[Any, ...]:
    out = []
    for name, value in zip(LOOP_PASS_COLUMNS, row, strict=True):
        if name in _PASS_INT_COLUMNS:
            value = _int(value)
        elif name == "elapsed_seconds" and not isinstance(value, (int, float)):
            value = None
        out.append(value)
    return tuple(out)


def _write_coverage(
    srcdb: sqlite3.Connection, dst: sqlite3.Connection, source: str
) -> list[tuple]:
    dst.execute("DELETE FROM coverage WHERE source = ?", (source,))
    rows = srcdb.execute(
        "SELECT kind, MIN(ts), MAX(ts), COUNT(*) FROM events GROUP BY kind"
    ).fetchall()
    total_n = sum(r[3] for r in rows)
    if not rows:
        return rows
    first, last = min(r[1] for r in rows), max(r[2] for r in rows)
    dst.execute(
        "INSERT INTO coverage (source, kind, first_ts, last_ts, n) VALUES (?, '*', ?, ?, ?)",
        (source, first, last, total_n),
    )
    admitted = [
        r for r in rows if source != ORCHESTRATOR_SOURCE or str(r[0]).startswith("self_deploy_")
    ]
    dst.executemany(
        "INSERT INTO coverage (source, kind, first_ts, last_ts, n) VALUES (?, ?, ?, ?, ?)",
        [(source, str(k), lo, hi, n) for k, lo, hi, n in admitted],
    )
    return admitted


def _write_pulse(srcdb: sqlite3.Connection, dst: sqlite3.Connection, source: str) -> None:
    dst.execute("DELETE FROM pulse WHERE source = ?", (source,))
    deploys_only = source == ORCHESTRATOR_SOURCE
    for hour, is_dispatch in srcdb.execute(
        "SELECT DISTINCT substr(ts, 1, 13), kind = 'dispatch' FROM events"
    ):
        dst.execute("INSERT OR IGNORE INTO pulse VALUES (?, 'events', ?)", (source, hour))
        if is_dispatch and not deploys_only:
            dst.execute("INSERT OR IGNORE INTO pulse VALUES (?, 'dispatch', ?)", (source, hour))
    if not deploys_only:
        dst.execute(
            "INSERT OR IGNORE INTO pulse SELECT source, 'loop_pass', substr(completed_at, 1, 13)"
            " FROM loop_passes WHERE source = ? AND completed_at IS NOT NULL",
            (source,),
        )


def _wipe_source(dst: sqlite3.Connection, source: str) -> None:
    for table in SOURCE_SCOPED_TABLES:
        dst.execute(f"DELETE FROM {table} WHERE source = ?", (source,))


_NO_GLOBAL_ROWS = "9999-12-31T23:59:59Z"


def _kind_filter(dst: sqlite3.Connection, source: str) -> tuple[str, tuple[str, ...]]:
    if source == FLEET_SOURCE:
        kinds = sorted(HANDLERS)
        return f"kind IN ({', '.join('?' for _ in kinds)})", tuple(kinds)
    if source == ORCHESTRATOR_SOURCE:
        kinds = sorted(k for k in HANDLERS if k.startswith("self_deploy_"))
        return f"kind IN ({', '.join('?' for _ in kinds)})", tuple(kinds)
    ordinary = sorted(k for k in HANDLERS if k not in GLOBAL_ONLY_KINDS)
    first = dict(
        dst.execute(
            "SELECT kind, first_ts FROM coverage WHERE source = ? AND first_ts IS NOT NULL",
            (FLEET_SOURCE,),
        ).fetchall()
    )
    clauses = [f"kind IN ({', '.join('?' for _ in ordinary)})"]
    args: list[str] = list(ordinary)
    for kind in sorted(GLOBAL_ONLY_KINDS & HANDLERS.keys()):
        clauses.append("(kind = ? AND ts < ?)")
        args += [kind, first.get(kind, _NO_GLOBAL_ROWS)]
    return " OR ".join(clauses), tuple(args)


def _ingest_source(dst: sqlite3.Connection, source: str, db: Path, cutoff: str) -> SourceResult:
    srcdb, err = src.open_events_ro(db)
    if srcdb is None:
        return SourceResult(source, 0, 0, False, err)
    try:
        max_id = srcdb.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
        dst.execute("BEGIN IMMEDIATE")
        try:
            row = dst.execute(
                "SELECT max_id FROM watermarks WHERE source = ?", (source,)
            ).fetchone()
            wm = row[0] if row else 0
            rebuilt = wm > max_id
            if rebuilt:
                wm = 0
            kind_sql, kind_args = _kind_filter(dst, source)
            events = srcdb.execute(
                "SELECT id, ts, kind, payload, pr_number, issue_number FROM events"
                f" WHERE (id > ? OR ts >= ?) AND id <= ? AND ({kind_sql})"
                " AND NOT (kind = 'reconcile' AND CASE WHEN json_valid(payload)"
                f" THEN json_extract(payload, '$.kind') END IS '{_STALE_RECONCILE}') ORDER BY id",
                (wm, cutoff, max_id, *kind_args),
            )
            if wm == 0:
                _wipe_source(dst, source)
            else:
                for table in WINDOWED_TABLES:
                    dst.execute(
                        f"DELETE FROM {table} WHERE source = ? AND (ts >= ? OR src_id > ?)",
                        (source, cutoff, wm),
                    )
            ingested = rederived = 0
            for raw in events:
                ev = _decode(raw)
                if ev["id"] > wm:
                    ingested += 1
                else:
                    rederived += 1
                for table, cols in derive_event(source, ev):
                    _insert(dst, table, cols)
            if source not in (FLEET_SOURCE, ORCHESTRATOR_SOURCE):
                _copy_loop_passes(srcdb, dst, source, cutoff if wm else None)
            coverage_rows = _write_coverage(srcdb, dst, source)
            _write_pulse(srcdb, dst, source)
            dst.execute(
                "INSERT OR REPLACE INTO watermarks (source, max_id) VALUES (?, ?)",
                (source, max_id),
            )
            dst.execute("COMMIT")
        except BaseException:
            dst.execute("ROLLBACK")
            raise
        unclassified = {
            str(kind): int(n)
            for kind, _first, _last, n in coverage_rows
            if not is_classified(str(kind))
        }
        return SourceResult(source, ingested, rederived, rebuilt, unclassified=unclassified)
    except sqlite3.Error as exc:
        return SourceResult(source, 0, 0, False, f"{type(exc).__name__}: {exc}")
    finally:
        srcdb.close()


def _record_unclassified(dst: sqlite3.Connection, results: tuple[SourceResult, ...]) -> None:
    row = dst.execute("SELECT value FROM meta WHERE key = 'unclassified_kinds'").fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
        previous = {kind for counts in stored.values() for kind in counts}
    except (ValueError, AttributeError, TypeError):
        stored, previous = {}, set()
    unclassified: dict[str, dict[str, int]] = {}
    for s in results:
        carried = stored.get(s.source) if s.error else None
        if isinstance(carried, dict) and carried:
            unclassified[s.source] = carried
        elif s.unclassified:
            unclassified[s.source] = s.unclassified
    current = sorted({kind for counts in unclassified.values() for kind in counts})
    if set(current) != previous:
        log.warning(
            "dashboard rollup: %d event kind(s) not interpreted: %s",
            len(current),
            ", ".join(current),
        )
    dst.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('unclassified_kinds', ?)",
        (json.dumps(unclassified, sort_keys=True),),
    )


def run_rollup(sources: RollupSources, now: datetime) -> RollupResult:
    dst, db_rebuilt, err = _open_dashboard_db(sources.db_path)
    if dst is None:
        return RollupResult((), db_rebuilt, err, sources.registry_error)
    cutoff = _iso(now - WINDOW)
    try:
        plan = [(FLEET_SOURCE, sources.fleet_events_db), *sources.repos]
        if sources.orchestrator_events_db is not None:
            plan.append((ORCHESTRATOR_SOURCE, sources.orchestrator_events_db))
        results = tuple(_ingest_source(dst, s, db, cutoff) for s, db in plan)
        dst.execute("BEGIN IMMEDIATE")
        try:
            _record_unclassified(dst, results)
            dst.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('rolled_up_at', ?)",
                (_iso(now),),
            )
            dst.execute("COMMIT")
        except BaseException:
            dst.execute("ROLLBACK")
            raise
        return RollupResult(results, db_rebuilt, None, sources.registry_error)
    except sqlite3.Error as exc:
        return RollupResult((), db_rebuilt, f"{type(exc).__name__}: {exc}", sources.registry_error)
    finally:
        dst.close()
