from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import psutil

from . import safe_path
from .process_utils import _ancestor_guard_exempt_pids, get_process_start_time

logger = logging.getLogger(__name__)

_START_TIME_TOLERANCE_SECONDS = 1.0
_CONFIRM_SECONDS = 2.0


def _cwd_inside(worktree: Path, proc: psutil.Process) -> bool:
    try:
        cwd = proc.cwd()
    except (psutil.Error, OSError):
        return False
    return bool(cwd) and safe_path.contains(worktree, Path(cwd))


def _worker_anchored(worktree: Path, worker_pid: int, worker_start_time: float) -> bool:
    current = get_process_start_time(worker_pid)
    if current is None or abs(current - worker_start_time) > _START_TIME_TOLERANCE_SECONDS:
        return False
    try:
        return _cwd_inside(worktree, psutil.Process(worker_pid))
    except psutil.Error:
        return False


def _is_orphan(proc: psutil.Process) -> bool:
    try:
        ppid = proc.ppid()
        if ppid <= 0:
            return False
        created = proc.create_time()
        try:
            parent_created = psutil.Process(ppid).create_time()
        except psutil.NoSuchProcess:
            return True
        return parent_created > created
    except (psutil.Error, OSError):
        return False


def _fresh_processes() -> Iterator[psutil.Process]:
    for pid in psutil.pids():
        try:
            yield psutil.Process(pid)
        except (psutil.Error, OSError):
            continue


def _holders(
    worktree: Path, worker_pid: int, worker_start_time: float, exempt: frozenset[int]
) -> list[psutil.Process]:
    spared = exempt | {worker_pid}
    holders: list[psutil.Process] = []
    for proc in _fresh_processes():
        if proc.pid in spared:
            continue
        if not _cwd_inside(worktree, proc):
            continue
        try:
            started_before_worker = (
                proc.create_time() < worker_start_time - _START_TIME_TOLERANCE_SECONDS
            )
        except (psutil.Error, OSError):
            continue
        if started_before_worker or not _is_orphan(proc):
            continue
        holders.append(proc)
    return holders


def release_pipe_holders(
    worktree_path: Path, worker_pid: int | None, worker_start_time: float | None
) -> tuple[int, ...]:
    if not worker_pid or worker_pid <= 0 or worker_start_time is None:
        return ()
    try:
        if not worktree_path.is_absolute() or not worktree_path.is_dir():
            return ()
        if not _worker_anchored(worktree_path, worker_pid, worker_start_time):
            return ()
        victims = _holders(
            worktree_path, worker_pid, worker_start_time, _ancestor_guard_exempt_pids()
        )
        for proc in victims:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                continue
            except (psutil.Error, OSError):
                logger.warning(
                    "pipe-holder release: could not kill pid %d (issue #2794)",
                    proc.pid,
                    exc_info=True,
                )
        gone, alive = psutil.wait_procs(victims, timeout=_CONFIRM_SECONDS)
        for proc in alive:
            logger.warning("pipe-holder release: pid %d survived the kill", proc.pid)
        return tuple(sorted(proc.pid for proc in gone))
    except Exception:
        logger.warning("pipe-holder release raised; nothing reported", exc_info=True)
        return ()
