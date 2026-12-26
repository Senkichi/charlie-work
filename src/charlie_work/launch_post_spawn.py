from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import process_utils
from .config import WRITER_MARKER_FILENAME

logger = logging.getLogger(__name__)


def start_watcher_best_effort(
    start: Callable[..., object], process: Any, *args: Any, **kwargs: Any
) -> None:
    try:
        start(process, *args, **kwargs)
    except (OSError, RuntimeError) as exc:
        logger.warning("terminal record watcher did not start for pid %s: %s", process.pid, exc)


def abort_spawned_worker(
    pid: int,
    process_start_time: float | None,
    worktree_path: Path,
    session_id: str | None,
) -> None:
    try:
        killed = process_utils.kill_process_tree(pid, process_start_time)
    except Exception as exc:  # noqa: BLE001 - the caller must still return a value
        logger.warning("abort of spawned worker pid %s: kill_process_tree raised: %s", pid, exc)
    else:
        logger.warning("aborted spawned worker pid %s; killed_pids=%s", pid, killed)
    if not session_id:
        return
    marker_path = Path(worktree_path) / WRITER_MARKER_FILENAME
    try:
        with marker_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and data.get("session_id") == session_id:
            marker_path.unlink()
    except (OSError, ValueError):
        pass
