"""Durable worker terminal-status records and their exit watcher (issue #773).

Extracted verbatim from ``process_utils.py`` when that module crossed the
800-line file-size cap the #1442 high-water-mark ratchet enforces. This is
the free-function family that persists a worker process's terminal status to
``issue-<n>.<suffix>.terminal.json`` sidecars, reads it back for completion
classification, and spawns the daemon-thread watcher that captures the exit
at the moment it happens. ``process_utils.py`` re-exports every symbol here
through its facade import block (the same ``# noqa: F401 (deliberate
re-export)`` pattern it already uses for ``orphan_sweep`` and
``worker_launch``), so existing import paths keep working unchanged. The one
call-time patch seam whose module changes is
``_TERMINAL_STATUS_POLL_INTERVAL_SECONDS``: patch
``charlie_work.terminal_status._TERMINAL_STATUS_POLL_INTERVAL_SECONDS``.
"""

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
    """Path to a worker's durable terminal-status record.

    Named ``issue-<n>.<suffix>.terminal.json`` -- distinct from the adapter's
    own sidecar (``issue-<n>.<suffix>.json``) so the terminal record is never
    touched by sidecar reaping (``WorkerView.reap_sidecar``) and survives
    independently of it (issue #773). ``sidecar_suffix`` mirrors the adapter's
    own sidecar suffix (e.g. ``"claude"`` for ``adapter_kind="claude-code"``)
    purely so both files sit side by side and are easy to correlate by eye;
    readers should not need to know the suffix (see ``find_worker_terminal_status``).
    """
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
    """Atomically persist a worker process's terminal status (issue #773).

    Written by ``start_terminal_status_watcher`` once its ``Popen.poll()``
    loop observes the process has exited. Uses the tmp-file + ``replace()``
    pattern required by CLAUDE.md for every JSON state write so a reader (the
    orphan detector's polling pass) never observes a partially-written file.

    ``worker_outcome_written_at`` is the outcome file's own mtime (B5):
    ``ended_at`` is when the watcher saw the exit, not when a possibly
    leftover outcome file was written. Consumers use it as the freshness
    anchor when present and fall back to ``ended_at`` for older records.
    """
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
    """The worker's terminal-status record when it describes exactly this ``pid``.

    ``None`` when there is no record, it is unreadable, or it belongs to a
    different process -- a stale record from an earlier attempt must never speak
    for this one. Never raises.
    """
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
    """True when this exact worker process exited 0 AND handed off a worker outcome.

    Ground truth that the session finished its task, so its log tail is the
    model's own completion prose, not a provider error. Log-tail throttle
    markers ("rate limit", "usage limit") false-positive on that prose whenever
    the issue is *about* rate limits -- the #656 failure class, which recurred
    2026-09-29 when issue #2002's clean-exit worker armed a 76-minute repo
    throttle. Requires all three of: matching ``pid`` (a stale record from an
    earlier attempt must not vouch for this one), ``exit_code == 0``, and a
    ``worker_outcome`` dict (exit 0 alone is not enough -- the CLI's own exit
    status on a provider limit is not a contract we control). Never raises.
    """
    data = terminal_record_for_pid(sessions_dir, issue_number, sidecar_suffix, pid)
    return (
        data is not None
        and data.get("exit_code") == 0
        and isinstance(data.get("worker_outcome"), dict)
    )


def find_worker_terminal_status(sessions_dir: Path, issue_number: int) -> dict[str, Any] | None:
    """Return the most recently written terminal-status record for ``issue_number``.

    Globs ``issue-<n>.*.terminal.json`` rather than requiring a caller-known
    adapter suffix, because this is consulted by the state.json-driven orphan
    sweep (``workflow._detect_and_handle_orphaned_workers``), which is
    explicitly the fallback path for when an issue's own sidecar (and thus
    its adapter identity) may already be gone. Ties are broken by mtime so a
    redispatch's fresh record wins over a stale one left by an earlier
    attempt. Never raises: a missing directory, no matching file, an
    unreadable file, or malformed JSON all resolve to ``None`` -- this is the
    "no terminal record" case that callers must treat as today's legacy
    behavior (issue #773 acceptance criterion: fully backward compatible
    when no record exists).
    """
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


# Sleep interval for the terminal-status watcher's poll() loop. Workers run
# for minutes, so this granularity costs nothing; kept as a named constant
# (rather than an inline literal) since it's the one knob that trades
# poll-loop wakeups against exit-timestamp precision.
_TERMINAL_STATUS_POLL_INTERVAL_SECONDS = 2.0


def start_terminal_status_watcher(
    process: subprocess.Popen[Any], path: Path, worktree_path: Path | None = None
) -> threading.Thread:
    """Spawn a daemon thread that records ``process``'s terminal status at exit.

    This is the durable half of issue #773's fix: reading ``GetExitCodeProcess``
    at orphan-sweep poll time is unreliable (the sweep runs every
    ``full_pass_interval_seconds`` -- 300s by default -- by which point the
    process is long reaped and the PID may already be recycled), so the exit
    code must be captured once, at the moment the process actually exits, and
    persisted where a later poll can find it.

    When ``worktree_path`` is provided, the watcher also reads the worker's
    structured outcome file (``WORKER_OUTCOME_FILENAME``) after the process
    exits and copies it into the durable terminal status. This preserves the
    worker's push/PR-failure signal even after the worktree is removed
    (issue #935).

    Does NOT call ``Popen.wait()`` or ``Popen.communicate()`` -- on the caller
    thread or any other. CLAUDE.md's "adapters must not block on worker
    completion" invariant bans those two calls outright, not just a
    caller-thread version of them (this project was previously bitten by
    exactly this deadlock class). Instead this polls ``Popen.poll()`` in a
    sleep loop, so the banned calls are structurally absent from every code
    path here -- a later edit cannot reintroduce the deadlock class by moving
    a `wait()`/`communicate()` call onto a different thread, because there is
    no such call to move. Never raises: a failure inside the thread (a
    poll() error, or a write failure) is swallowed, since this is best-effort
    telemetry that must not crash the orchestrator or the worker's own I/O
    (drained by the tee splitter child process spawned by
    ``claude_code.launch_claude_worker`` — not by a reader thread here).
    """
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
                # Local import to avoid a circular import: worktree.py already
                # imports is_pid_alive from this module (issue #935).
                from .config import WORKER_OUTCOME_FILENAME
                from .worktree import read_worker_outcome

                worker_outcome = read_worker_outcome(worktree_path)
                if worker_outcome is not None:
                    # B5: the file's mtime, not ``ended_at``, is when it was
                    # written; ``None`` on OS error (consumer falls back).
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
            # Best-effort telemetry: a write failure (disk full, permissions,
            # or -- observed under test mocking -- a non-JSON-serializable
            # field) must not raise inside a daemon thread the caller isn't
            # watching. Narrower than OSError deliberately, matching the
            # `_tee_output` thread's `except Exception` precedent elsewhere
            # in this codebase (claude_code.py) for the same reason.
            pass

    thread = threading.Thread(target=_watch, daemon=True, name=f"terminal-status-watcher-{pid}")
    thread.start()
    return thread
