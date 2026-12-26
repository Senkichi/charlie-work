"""Post-spawn launch tail shared by the three launch functions (issue #3354).

The Operator's rule: a spawned Worker is either recorded in a Sidecar or
stopped. Every step before ``Popen`` has an error path that tears down and
returns an error record; once ``Popen`` has returned a process, a raise
leaves it running with no Sidecar naming its pid — ``worker.iter_workers``
builds the live Worker set from Sidecars only, so stall detection, reaping
and health classification never see it while it can still push and open PRs.

- A Sidecar write that fails after a successful spawn aborts the launch:
  ``abort_spawned_worker`` kills the process tree and strips this launch's
  Writer marker, and the caller returns an error value through its existing
  seam (exactly one ``launch_failed``).
- A Terminal-record watcher that fails to start is logged and the launch
  continues: the Sidecar still records the pid, and only the Terminal record
  (exit evidence) is lost.

Both helpers never raise, and neither blocks on Worker completion — the
non-blocking-adapter invariant holds at the abort seam too.
"""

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
    """Start the Terminal-record watcher; a start failure is logged, not raised.

    ``threading.Thread.start`` raises ``RuntimeError`` when no thread can be
    started and the setup before it can raise ``OSError``; either way the
    Sidecar written on the success path still records the pid, so only the
    Terminal record (exit evidence) is lost and the launch proceeds.
    """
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
    """Stop a spawned Worker whose post-spawn Sidecar write failed.

    Kills the process tree by pid and ``process_start_time`` (the same
    PID-recycling fingerprint every ``kill_process_tree`` call site uses) —
    the caller kills before teardown so the checkout is never removed under
    a live process. ``kill_process_tree`` is reached through the module
    attribute so tests can patch it; a raise inside it is logged, not
    propagated, because the caller must still return a value. The WARNING
    names the pid so the ``worker launch:`` INFO line already logged for it
    is paired with its abort in the log.

    The Writer marker is removed only when ``session_id`` is truthy and the
    marker's JSON ``session_id`` equals it — the rule
    ``worker.WorkerView._remove_writer_marker`` uses, so an operator claim
    marker survives.
    """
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
        # OSError covers missing/unreadable/unlinkable markers; ValueError
        # covers JSONDecodeError and UnicodeDecodeError on a corrupt marker.
        pass
