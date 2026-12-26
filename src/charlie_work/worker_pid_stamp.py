from __future__ import annotations

from typing import Any


def stamp_worker_process(entry: dict[str, Any], result: Any | None) -> None:
    pid = getattr(result, "pid", None)
    if pid is None:
        entry.pop("worker_pid", None)
        entry.pop("worker_process_start_time", None)
        return
    entry["worker_pid"] = pid
    entry["worker_process_start_time"] = getattr(result, "process_start_time", None)
