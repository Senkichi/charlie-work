from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)


def max_event_id(state_path: Path) -> int:
    from .instrumentation import _get_db

    conn = _get_db(state_path)
    if conn is None:
        return 0
    try:
        row = conn.execute("SELECT MAX(id) FROM events").fetchone()
    except sqlite3.Error as exc:
        logger.warning("Failed to read max event id: %s", exc)
        return 0
    return int(row[0]) if row is not None and row[0] is not None else 0
