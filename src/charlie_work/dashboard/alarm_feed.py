from __future__ import annotations

import sqlite3
from datetime import datetime

from .. import heartbeat_alarms_fleet as alarms
from . import sources as src
from .now_types import FindingLike


def loop_pass_findings(
    now: datetime, fleet_dir_override: str | None = None
) -> tuple[FindingLike, ...]:
    found: list[FindingLike] = []
    for repo in src.enumerate_repos(fleet_dir_override):
        conn, _err = src.open_events_ro(repo.events_db)
        if conn is None:
            continue
        try:
            row = conn.execute("SELECT MAX(ts) FROM events WHERE kind = 'loop_started'").fetchone()
        except sqlite3.Error:
            continue
        finally:
            conn.close()
        newest = row[0] if row and isinstance(row[0], str) else None
        found.append(alarms.eval_loop_pass_freshness(repo.key, newest, now))
    return tuple(found)
