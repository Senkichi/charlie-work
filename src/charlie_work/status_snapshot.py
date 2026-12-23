from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from . import layout
from .atomic_write import write_json_atomic
from .command_result import CommandResult
from .state import utc_now

if TYPE_CHECKING:
    from .workflow import OrchestratorApp

_LOG = logging.getLogger(__name__)


def snapshot_path(paths_root: Path) -> Path:
    return layout.status_snapshot_path(paths_root)


def read_status_snapshot(app: OrchestratorApp) -> CommandResult | None:
    ttl = app.config.runtime.status_snapshot_ttl_seconds
    if ttl <= 0:
        return None
    path = snapshot_path(app.paths.root)
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            envelope = json.load(handle)
    except (json.JSONDecodeError, OSError, ValueError):
        return None
    if not isinstance(envelope, dict):
        return None
    written_at = envelope.get("snapshot_written_at")
    if not isinstance(written_at, str):
        return None
    try:
        written_ts = datetime.fromisoformat(written_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    age = (datetime.now(UTC) - written_ts).total_seconds()
    if age > ttl:
        return None
    data = envelope.get("data")
    if not isinstance(data, dict):
        return None
    data = dict(data)
    data["snapshot_written_at"] = written_at
    data["cache_age_seconds"] = round(age, 1)
    return CommandResult(True, "status complete (cached)", data)


def write_status_snapshot(app: OrchestratorApp) -> None:
    try:
        result = app.status(use_cache=False)
        if not result.ok:
            return
        envelope = {
            "snapshot_written_at": utc_now(),
            "data": result.data,
        }
        path = snapshot_path(app.paths.root)
        write_json_atomic(path, envelope)
    except Exception:
        _LOG.warning("status snapshot write failed for %s", app.repo_root, exc_info=True)
