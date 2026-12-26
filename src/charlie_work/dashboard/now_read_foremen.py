from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from ..safe_path import contains
from .now_types import ForemanItemRead
from .sources import _parse_utc, read_json_file

FOREMEN_DIRNAME = "foremen"
ITEMS_FILENAME = "items.json"

_FOREMAN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")

_NEEDS_KINDS = frozenset({"decision", "permission"})


_STATUSES = frozenset({"open", "snoozed", "answered", "dismissed"})


def _record_open(record: dict[str, Any], now: datetime) -> bool:
    status = record.get("status")
    if status not in _STATUSES:
        status = "open"
    if status == "open":
        return True
    if status != "snoozed":
        return False
    until = _parse_utc(record.get("snoozed_until"))
    return until is None or until <= now


def _decode(foreman: str, record: Any, now: datetime) -> ForemanItemRead | None:
    if not isinstance(record, dict):
        return None
    kind = record.get("kind")
    if kind not in _NEEDS_KINDS or not _record_open(record, now):
        return None
    item_id = record.get("id")
    if not isinstance(item_id, str):
        return None
    question = record.get("question")
    text = record.get("text")
    options = record.get("options")
    option_count = len(options) if isinstance(options, list) else 0
    recommended = record.get("recommended")
    if not isinstance(recommended, int) or not 0 <= recommended < option_count:
        recommended = None
    command = record.get("command")
    return ForemanItemRead(
        foreman=foreman,
        item_id=item_id,
        kind=kind,
        text=question if isinstance(question, str) else (text if isinstance(text, str) else ""),
        command=command if isinstance(command, str) else None,
        recommended=recommended,
        created_at=_parse_utc(record.get("created_at")),
    )


def read_foreman_items(fleet_dir: Path, now: datetime) -> tuple[ForemanItemRead, ...]:
    root = Path(fleet_dir) / FOREMEN_DIRNAME
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return ()
    out: list[ForemanItemRead] = []
    for entry in entries:
        if not entry.is_dir() or not _FOREMAN_NAME_RE.fullmatch(entry.name):
            continue
        if not contains(root, entry):
            continue
        read = read_json_file(entry / ITEMS_FILENAME)
        records = read.data.get("items") if read.data is not None else None
        if not isinstance(records, list):
            continue
        for record in records:
            decoded = _decode(entry.name, record, now)
            if decoded is not None:
                out.append(decoded)
    return tuple(out)


__all__ = ["read_foreman_items"]
