from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import charlie_work.posix_processes as posix_processes

from . import host as _host
from .process_chain import ancestor_chain_pids
from .process_chain import ProcRow as _ProcRow  # noqa: F401 (deliberate re-export)
from .process_chain import posix_process_ppid_snapshot as _posix_process_ppid_snapshot
from .process_chain import win32_ancestor_rows as _win32_ancestor_rows
from .process_chain import win32_process_ppid_snapshot as _win32_process_ppid_snapshot  # noqa: F401 (deliberate re-export)
from .subprocess_runner import command_failure_message, run_captured

logger = logging.getLogger(__name__)


_MAX_ANCESTOR_CHAIN_HOPS = 64


def _self_ancestor_pids() -> frozenset[int]:
    self_pid = os.getpid()
    try:
        if os.name == "nt" or sys.platform == "darwin":
            ppid_by_pid = _win32_ancestor_rows(self_pid, max_hops=_MAX_ANCESTOR_CHAIN_HOPS)
        else:
            ppid_by_pid = _posix_process_ppid_snapshot()
    except Exception:
        logger.warning(
            "process ppid snapshot raised; ancestor kill guard degrades to self-pid only",
            exc_info=True,
        )
        ppid_by_pid = {}
    if not ppid_by_pid:
        logger.warning(
            "process ppid snapshot unavailable or empty; ancestor kill guard "
            "degrades to self-pid %d only (os.name=%r)",
            self_pid,
            os.name,
        )
    return frozenset(ancestor_chain_pids(self_pid, ppid_by_pid, max_hops=_MAX_ANCESTOR_CHAIN_HOPS))


_MIN_SWEEP_WORKTREE_PATH_LENGTH = 8

_SWEEP_PATH_FORBIDDEN_CHARS = '*?[]"'


def sweep_orphan_processes(worktree_path: str) -> list[dict[str, Any]]:
    orphans: list[dict[str, Any]] = []

    needle = worktree_path.strip()
    if (
        len(needle) < _MIN_SWEEP_WORKTREE_PATH_LENGTH
        or ("/" not in needle and "\\" not in needle)
        or any(ch in needle for ch in _SWEEP_PATH_FORBIDDEN_CHARS)
    ):
        return orphans

    if os.name != "nt":
        rows, _error = posix_processes.list_processes_ps()
        return [
            {"pid": row.pid, "name": row.name, "command_line": row.command_line}
            for row in rows
            if row.pid > 0 and needle in row.command_line
        ]

    if not shutil.which("powershell"):
        return orphans

    result = run_captured(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f'Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like "*{needle}*" }} | Select-Object ProcessId, CommandLine, Name | ConvertTo-Json -AsArray',
        ],
        cwd=Path.cwd(),
        timeout_seconds=10,
    )
    if result.returncode != 0:
        return orphans

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return orphans

    if not isinstance(data, list):
        return orphans

    for proc in data:
        if not isinstance(proc, dict):
            continue
        try:
            pid = int(proc["ProcessId"])
        except (KeyError, ValueError, TypeError):
            continue
        if pid <= 0:
            continue
        orphans.append(
            {
                "pid": pid,
                "name": str(proc.get("Name") or ""),
                "command_line": str(proc.get("CommandLine") or ""),
            }
        )

    return orphans


def _enumerate_fingerprinted_children(pid: int) -> dict[int, float | None]:
    from .process_utils import _enumerate_child_pids, get_process_start_time

    return {child: get_process_start_time(child) for child in _enumerate_child_pids(pid)}


_CHILD_KILL_CONFIRM_SECONDS = 1.0
_CHILD_KILL_CONFIRM_POLL_SECONDS = 0.05


def _reap_enumerated_children(
    root_pid: int,
    child_starts: Mapping[int, float | None],
    exempt_pids: frozenset[int],
    expected_root_start_time: float | None,
) -> list[int]:
    from .process_utils import get_process_start_time, run_captured

    probe = _host.current().probe

    root_start = expected_root_start_time
    if root_start is None:
        root_start = get_process_start_time(root_pid)

    confirmed_dead: list[int] = []
    for child, start in child_starts.items():
        if child in exempt_pids:
            logger.warning(
                "kill_process_tree: enumerated 'child' pid %d of %d is this process or "
                "a caller ancestor; refusing to touch it (stale ParentProcessId or "
                "bogus enumeration)",
                child,
                root_pid,
            )
            continue
        if start is None:
            if not probe.is_alive(child):
                confirmed_dead.append(child)
            else:
                logger.warning(
                    "kill_process_tree: child %d of %d survived the tree kill but has "
                    "no start-time fingerprint; refusing an identity-unpinned kill",
                    child,
                    root_pid,
                )
            continue
        if not probe.is_alive(child, start):
            confirmed_dead.append(child)
            continue
        if os.name == "nt" and root_start is not None and start <= root_start:
            logger.warning(
                "kill_process_tree: enumerated 'child' %d of %d was created before its "
                "parent (start %.3f <= %.3f); stale ParentProcessId on a recycled pid, "
                "not a child -- refusing individual kill",
                child,
                root_pid,
                start,
                root_start,
            )
            continue
        current = get_process_start_time(child)
        if current is None or abs(current - start) > 1.0:
            logger.warning(
                "kill_process_tree: child %d of %d reads alive but its start time is no "
                "longer verifiable; refusing an identity-unpinned kill",
                child,
                root_pid,
            )
            continue
        kill_detail = ""
        try:
            if os.name == "nt":
                kill_command = ["taskkill", "/T", "/F", "/PID", str(child)]
                kill_result = run_captured(
                    kill_command,
                    cwd=Path.cwd(),
                    timeout_seconds=10,
                )
                if not kill_result.ok:
                    kill_detail = "; direct kill failed: " + command_failure_message(
                        kill_command, kill_result, "no diagnostic output"
                    )
            else:
                os.kill(child, signal.SIGKILL)
        except Exception as exc:
            kill_detail = f"; direct kill raised {exc!r}"
        deadline = time.monotonic() + _CHILD_KILL_CONFIRM_SECONDS
        while time.monotonic() < deadline:
            if not probe.is_alive(child, start):
                confirmed_dead.append(child)
                break
            time.sleep(_CHILD_KILL_CONFIRM_POLL_SECONDS)
        else:
            logger.warning(
                "kill_process_tree: child %d of %d survived the tree kill and a direct "
                "kill -- still alive%s",
                child,
                root_pid,
                kill_detail,
            )
    return confirmed_dead
