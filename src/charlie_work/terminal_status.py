from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .atomic_write import write_json_atomic


def worker_terminal_status_path(
    sessions_dir: Path, issue_number: int, sidecar_suffix: str
) -> Path:
    return sessions_dir / f"issue-{issue_number}.{sidecar_suffix}.terminal.json"


def write_worker_terminal_status(
    path: Path,
    *,
    pid: int,
    exit_code: int | None,
    started_at: str,
    ended_at: str,
    duration_seconds: float,
    worker_outcome: dict[str, Any] | None = None,
    worker_outcome_written_at: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "pid": pid,
        "exit_code": exit_code,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
    }
    if worker_outcome is not None:
        payload["worker_outcome"] = worker_outcome
    if worker_outcome_written_at is not None:
        payload["worker_outcome_written_at"] = worker_outcome_written_at
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, payload)


def terminal_record_for_pid(
    sessions_dir: Path, issue_number: int, sidecar_suffix: str, pid: Any
) -> dict[str, Any] | None:
    path = worker_terminal_status_path(sessions_dir, issue_number, sidecar_suffix)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or pid is None:
        return None
    try:
        same_process = int(data.get("pid")) == int(pid)
    except (TypeError, ValueError):
        return None
    return data if same_process else None


def terminal_record_proves_completion(
    sessions_dir: Path, issue_number: int, sidecar_suffix: str, pid: Any
) -> bool:
    data = terminal_record_for_pid(sessions_dir, issue_number, sidecar_suffix, pid)
    return (
        data is not None
        and data.get("exit_code") == 0
        and isinstance(data.get("worker_outcome"), dict)
    )


def find_worker_terminal_status(sessions_dir: Path, issue_number: int) -> dict[str, Any] | None:
    if not sessions_dir.is_dir():
        return None
    candidates = list(sessions_dir.glob(f"issue-{issue_number}.*.terminal.json"))
    if not candidates:
        return None

    def _mtime(candidate: Path) -> float:
        try:
            return candidate.stat().st_mtime
        except OSError:
            return -1.0

    candidates.sort(key=_mtime, reverse=True)
    for candidate in candidates:
        try:
            with candidate.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return None


_TERMINAL_STATUS_POLL_INTERVAL_SECONDS = 2.0


def start_terminal_status_watcher(
    process: subprocess.Popen[Any], path: Path, worktree_path: Path | None = None
) -> threading.Thread:
    pid = process.pid
    started_monotonic = time.monotonic()
    started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def _watch() -> None:
        try:
            while process.poll() is None:
                time.sleep(_TERMINAL_STATUS_POLL_INTERVAL_SECONDS)
            exit_code = process.returncode
        except Exception:
            exit_code = None
        duration_seconds = time.monotonic() - started_monotonic
        ended_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        try:
            worker_outcome = None
            worker_outcome_written_at = None
            if worktree_path is not None:
                from .config import WORKER_OUTCOME_FILENAME
                from .worktree import read_worker_outcome

                worker_outcome = read_worker_outcome(worktree_path)
                if worker_outcome is not None:
                    try:
                        mtime = (worktree_path / WORKER_OUTCOME_FILENAME).stat().st_mtime
                        written = datetime.fromtimestamp(mtime, tz=UTC)
                        worker_outcome_written_at = written.isoformat().replace("+00:00", "Z")
                    except OSError:
                        pass
            write_worker_terminal_status(
                path,
                pid=pid,
                exit_code=exit_code,
                started_at=started_at,
                ended_at=ended_at,
                duration_seconds=duration_seconds,
                worker_outcome_written_at=worker_outcome_written_at,
                worker_outcome=worker_outcome,
            )
        except Exception:
            pass

    thread = threading.Thread(target=_watch, daemon=True, name=f"terminal-status-watcher-{pid}")
    thread.start()
    return thread
