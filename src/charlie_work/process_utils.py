from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil

from .orphan_sweep import (  # noqa: F401  (deliberate re-export)
    _enumerate_fingerprinted_children,
    _reap_enumerated_children,
    _self_ancestor_pids,
    sweep_orphan_processes,
)
from .process_chain import _optional_bulk_ppid_map
from .posix_processes import list_processes_ps
from .subprocess_runner import no_console_window_kwargs, run_captured
from .terminal_status import (  # noqa: F401  (deliberate re-export)
    _TERMINAL_STATUS_POLL_INTERVAL_SECONDS,
    find_worker_terminal_status,
    start_terminal_status_watcher,
    terminal_record_for_pid,
    terminal_record_proves_completion,
    worker_terminal_status_path,
    write_worker_terminal_status,
)
from .worker_launch import CpuPriority, popen_worker  # noqa: F401 (deliberate re-export)

logger = logging.getLogger(__name__)


def parse_proc_stat_starttime(stat_text: str) -> int | None:
    _, sep, after_paren = stat_text.rpartition(")")
    if not sep:
        return None

    after_comm = after_paren.strip().split()

    if len(after_comm) < 20:
        return None

    try:
        return int(after_comm[19])
    except (ValueError, IndexError):
        return None


def is_session_stalled(
    log_path: Path,
    stall_threshold_minutes: int,
    terminal_error_markers: Sequence[str] | None = None,
) -> tuple[bool, str | None]:
    if not log_path.exists():
        return False, None

    try:
        log_mtime = datetime.fromtimestamp(log_path.stat().st_mtime, tz=UTC)
        age = datetime.now(UTC) - log_mtime
        is_stalled_by_mtime = age > timedelta(minutes=stall_threshold_minutes)

        last_log_line = None
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            lines = log_text.splitlines()
            if lines:
                last_log_line = lines[-1].strip()
        except OSError:
            last_log_line = None

        if terminal_error_markers is None:
            terminal_error_patterns = [
                "Error: A tool was rejected",
                "Error: Agent error:",
            ]
        else:
            terminal_error_patterns = terminal_error_markers

        has_terminal_error = False
        if last_log_line:
            for pattern in terminal_error_patterns:
                if pattern in last_log_line:
                    has_terminal_error = True
                    break

        is_stalled = is_stalled_by_mtime or has_terminal_error
        return is_stalled, last_log_line
    except OSError:
        return False, None


def _enumerate_child_pids(pid: int) -> list[int]:
    children = []

    if os.name == "nt":
        try:
            ppids = _optional_bulk_ppid_map()
        except Exception:
            ppids = None
        if ppids is not None:
            return sorted(child for child, parent in ppids.items() if parent == pid)
        try:
            if shutil.which("powershell"):
                result = subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        f'Get-CimInstance Win32_Process -Filter "ParentProcessId={pid}" | Select-Object -ExpandProperty ProcessId',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    **no_console_window_kwargs(),
                )
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line and line.isdigit():
                        children.append(int(line))
            else:
                if shutil.which("wmic"):
                    result = subprocess.run(
                        ["wmic", "process", "where", f"ParentProcessId={pid}", "get", "ProcessId"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        **no_console_window_kwargs(),
                    )
                    for line in result.stdout.splitlines():
                        line = line.strip()
                        if line and line.isdigit():
                            children.append(int(line))
        except (
            subprocess.TimeoutExpired,
            subprocess.SubprocessError,
            ValueError,
            OSError,
        ):
            pass
    else:
        try:
            proc_path = Path("/proc")
            if not proc_path.exists():
                return [row.pid for row in list_processes_ps()[0] if row.ppid == pid]

            for entry in proc_path.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat_path = entry / "stat"
                    if not stat_path.exists():
                        continue
                    stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
                    _, _, after_paren = stat_text.rpartition(")")
                    fields = after_paren.strip().split()
                    if len(fields) >= 4:
                        ppid = int(fields[1])
                        if ppid == pid:
                            children.append(int(entry.name))
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            pass

    return children


def get_process_start_time(pid: int) -> float | None:
    if pid <= 0:
        return None

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        _WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            creation_time = wintypes.FILETIME()
            exit_time = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation_time),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                filetime = (creation_time.dwHighDateTime << 32) | creation_time.dwLowDateTime
                return filetime / 10_000_000 - 11644473600
            return None
        finally:
            kernel32.CloseHandle(handle)
    elif sys.platform == "darwin":
        try:
            return psutil.Process(pid).create_time()
        except (psutil.Error, OSError):
            return None
    else:
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                stat = f.read()
            starttime_ticks = parse_proc_stat_starttime(stat)
            if starttime_ticks is None:
                return None
            tick_hz = os.sysconf("SC_CLK_TCK")
            if tick_hz <= 0:
                tick_hz = 100
            try:
                with open("/proc/uptime", "r") as f:
                    uptime_seconds = float(f.read().split()[0])
            except (OSError, ValueError, IndexError):
                return None
            boot_time = time.time() - uptime_seconds
            return boot_time + (starttime_ticks / tick_hz)
        except (OSError, ValueError, IndexError):
            return None


def is_pid_alive(pid: int, expected_start_time: float | None = None) -> bool:
    if pid <= 0:
        return False

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        _WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        _WIN_STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if exit_code.value != _WIN_STILL_ACTIVE:
                    return False
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except (OSError, ValueError):
            return False

    if expected_start_time is not None:
        current_start_time = get_process_start_time(pid)
        if current_start_time is None:
            return True
        if abs(current_start_time - expected_start_time) > 1.0:
            return False

    return True


def _ancestor_guard_exempt_pids() -> frozenset[int]:
    try:
        return _self_ancestor_pids()
    except Exception:
        logger.warning(
            "ancestor-pid lookup raised; kill guard degrades to self-pid only",
            exc_info=True,
        )
        return frozenset({os.getpid()})


def kill_process_tree(pid: int, expected_start_time: float | None = None) -> list[int]:
    killed_pids = []

    if pid <= 0:
        return killed_pids

    if pid in (exempt_pids := _ancestor_guard_exempt_pids()):
        logger.warning(
            "kill_process_tree refused pid %d: target is this process or a caller ancestor",
            pid,
        )
        return killed_pids

    if expected_start_time is not None:
        current_start_time = get_process_start_time(pid)

        if current_start_time is None:
            return killed_pids

        if abs(current_start_time - expected_start_time) > 1.0:
            return killed_pids

    child_starts = _enumerate_fingerprinted_children(pid)

    try:
        if os.name == "nt":
            result = run_captured(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                cwd=Path.cwd(),
                timeout_seconds=10,
            )
            if result.returncode in (0, 1) or not is_pid_alive(pid):
                killed_pids.append(pid)
        else:
            try:
                pgid = os.getpgid(pid)
                if pgid == os.getpgid(0):
                    return killed_pids
                os.killpg(pgid, 9)
                killed_pids.append(pid)
            except (ProcessLookupError, OSError):
                pass
    except Exception:
        pass

    if pid in killed_pids:
        killed_pids.extend(
            _reap_enumerated_children(pid, child_starts, exempt_pids, expected_start_time)
        )
    return killed_pids


def kill_orphan_pid(pid: int) -> None:
    if pid <= 0:
        return
    if pid in _ancestor_guard_exempt_pids():
        logger.warning(
            "kill_orphan_pid refused pid %d: target is this process or a caller ancestor",
            pid,
        )
        return
    try:
        if os.name == "nt":
            run_captured(
                ["taskkill", "/F", "/PID", str(pid)],
                cwd=Path.cwd(),
                timeout_seconds=10,
            )
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError, FileNotFoundError):
        pass
