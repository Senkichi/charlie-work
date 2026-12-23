from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from charlie_work.heartbeat_alarms import emit
from charlie_work.heartbeat_alarms_fleet import eval_notify_digest

NOTIFY_RESOLUTION_EVENT_KIND = "notify_resolution"
NOTIFY_DIGEST_STALE_EVENT_KIND = "notify_digest_stale"


class SupportsReport(Protocol):
    def ok(self, check: str, facts: str) -> None: ...

    def warn(self, check: str, detail: str) -> None: ...

    def anom(self, check: str, detail: str) -> None: ...


def check_notify_digest_freshness(
    report: SupportsReport,
    *,
    now: datetime,
    ndc: Any,
    fleet_dir: Path,
    parse_iso: Callable[[str | None], datetime | None],
    stale_hours: int,
) -> None:
    check = "notify-digest"
    db_path = fleet_dir / "events.db"
    if not db_path.exists():
        report.warn(
            check,
            "no fleet events.db -- the supervisor has never reported a "
            "notify resolution on this host",
        )
        return

    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        report.warn(check, f"cannot check notify digest: fleet events.db unreadable: {exc}")
        return

    try:
        try:
            table_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table_row is None:
                report.warn(check, "fleet events.db has no events table yet")
                return
            res_row = conn.execute(
                "SELECT ts, payload FROM events WHERE kind = ? ORDER BY id DESC LIMIT 1",
                (NOTIFY_RESOLUTION_EVENT_KIND,),
            ).fetchone()
            stale_rows = conn.execute(
                "SELECT ts FROM events WHERE kind = ?",
                (NOTIFY_DIGEST_STALE_EVENT_KIND,),
            ).fetchall()
        except sqlite3.Error as exc:
            report.warn(check, f"cannot check notify digest: fleet events.db unreadable: {exc}")
            return
    finally:
        conn.close()

    emit(
        report,
        eval_notify_digest(
            res_row,
            [ts for (ts,) in stale_rows],
            now,
            stale_hours,
            lambda path: ndc.probe_digest_file(path, now=now, parse_iso=parse_iso),
        ),
    )
