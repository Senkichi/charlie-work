from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import psutil

logger = logging.getLogger(__name__)

MAX_CHAIN_HOPS = 4096


class ProcRow(NamedTuple):
    ppid: int
    created: float | None = None


class _ProcessRowSource(Protocol):
    pid: int
    ppid: int
    created: float | None


def proc_rows(processes: Iterable[_ProcessRowSource]) -> dict[int, ProcRow]:
    return {proc.pid: ProcRow(ppid=proc.ppid, created=proc.created) for proc in processes}


def _bulk_ppid_map() -> dict[int, int]:
    platform = getattr(psutil, "_psplatform", None)
    bulk = getattr(platform, "ppid_map", None)
    if bulk is not None:
        return {int(pid): int(ppid) for pid, ppid in bulk().items()}
    rows: dict[int, int] = {}
    for proc in psutil.process_iter(["pid", "ppid"]):
        info = proc.info
        try:
            rows[int(info["pid"])] = int(info.get("ppid") or 0)
        except (KeyError, TypeError, ValueError):
            continue
    return rows


def _optional_bulk_ppid_map() -> dict[int, int] | None:
    platform = getattr(psutil, "_psplatform", None)
    if getattr(platform, "ppid_map", None) is None:
        return None
    try:
        return _bulk_ppid_map()
    except (psutil.Error, OSError):
        return None


def _bulk_create_time_map() -> dict[int, float | None] | None:
    proc_times = _optional_proc_times()
    if proc_times is None:
        return None
    times: dict[int, float | None] = {}
    for pid in psutil.pids():
        try:
            _user, _system, created = proc_times(pid)
        except ProcessLookupError:
            continue
        except (psutil.Error, OSError):
            stamp: float | None = None
        else:
            stamp = float(created) if isinstance(created, (int, float)) else None
        times[int(pid)] = stamp
    return times


def win32_process_ppid_snapshot() -> dict[int, ProcRow]:
    ppid_by_pid: dict[int, ProcRow] = {}
    try:
        ppids = _bulk_ppid_map()
        created_by_pid = _bulk_create_time_map()
        if created_by_pid is None:
            created_by_pid = {}
            for proc in psutil.process_iter(["pid", "create_time"]):
                info = proc.info
                try:
                    pid = int(info["pid"])
                except (KeyError, TypeError, ValueError):
                    continue
                created = info.get("create_time")
                created_by_pid[pid] = float(created) if isinstance(created, (int, float)) else None
        for pid, created in created_by_pid.items():
            ppid_by_pid[pid] = ProcRow(int(ppids.get(pid) or 0), created)
    except (psutil.Error, OSError):
        logger.warning("psutil process snapshot failed", exc_info=True)
        return {}
    return ppid_by_pid


def _optional_proc_times() -> Any:
    cext = getattr(getattr(psutil, "_psplatform", None), "cext", None)
    return getattr(cext, "proc_times", None)


def win32_ancestor_rows(pid: int, *, max_hops: int = MAX_CHAIN_HOPS) -> dict[int, ProcRow]:
    ppids = _optional_bulk_ppid_map()
    proc_times = _optional_proc_times()
    rows: dict[int, ProcRow] = {}
    current = pid
    for _ in range(max_hops):
        if current <= 0 or current in rows:
            break
        try:
            proc = psutil.Process(current)
            if ppids is not None and current in ppids:
                ppid = ppids[current]
            else:
                ppid = proc.ppid()
        except (psutil.Error, OSError):
            break
        if proc_times is not None:
            try:
                _user, _system, stamp = proc_times(current)
                created = float(stamp) if isinstance(stamp, (int, float)) else None
            except (psutil.Error, OSError):
                created = None
        else:
            try:
                created = proc.create_time()
            except (psutil.Error, OSError):
                created = None
        rows[current] = ProcRow(
            int(ppid or 0), float(created) if isinstance(created, (int, float)) else None
        )
        current = rows[current].ppid
    return rows


def posix_process_ppid_snapshot(proc_root: Path = Path("/proc")) -> dict[int, ProcRow]:
    ppid_by_pid: dict[int, ProcRow] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return ppid_by_pid
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            fields = stat_text.rpartition(")")[2].split()
            ppid_by_pid[int(entry.name)] = ProcRow(int(fields[1]))
        except (OSError, ValueError, IndexError):
            continue
    return ppid_by_pid


def ancestor_chain_pids(
    pid: int,
    rows: Mapping[int, ProcRow],
    *,
    max_hops: int = MAX_CHAIN_HOPS,
) -> tuple[int, ...]:
    chain = [pid]
    seen = {pid}
    current = pid
    for _ in range(max_hops):
        row = rows.get(current)
        if row is None:
            break
        parent = row.ppid
        if parent <= 0 or parent in seen:
            break
        parent_row = rows.get(parent)
        if (
            parent_row is not None
            and row.created is not None
            and parent_row.created is not None
            and parent_row.created > row.created
        ):
            break
        chain.append(parent)
        seen.add(parent)
        current = parent
    return tuple(chain)
