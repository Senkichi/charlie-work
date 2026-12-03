"""Shared utilities for process management across adapters."""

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
    """Parse /proc/<pid>/stat to extract the starttime field.

    Args:
        stat_text: The content of /proc/<pid>/stat as a string.

    Returns:
        The starttime value in clock ticks since boot, or None if parsing fails.

    The /proc/<pid>/stat format is:
        pid (comm) state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt
        cmajflt utime stime cutime cstime priority nice num_threads itrealvalue
        starttime vsize rss rsslim startcode endcode startstack kstkesp kstkeip
        signal blocked sigignore sigcatch wchan ...

    The comm field can contain spaces and parentheses, so we must split on the
    LAST ')' to correctly separate it from the remaining fields. Using rpartition
    ensures we handle embedded ')' characters in comm (e.g., "(tmux: (0) server)").
    """
    # Split on the LAST ')' to handle comm containing embedded ')'
    _, sep, after_paren = stat_text.rpartition(")")
    if not sep:
        # No ')' found - malformed stat line
        return None

    # After the comm field, we have the remaining space-separated fields
    after_comm = after_paren.strip().split()

    # starttime is at index 19 (0-indexed) after comm
    # Format: state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt
    #         cmajflt utime stime cutime cstime priority nice num_threads
    #         itrealvalue starttime ...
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
    """Check if a session is stalled based on log file mtime and terminal error markers.

    A session is stalled if:
    1. The log file's mtime is older than the stall threshold (default 20 minutes), OR
    2. The log ends with a terminal error marker (e.g., "Error: A tool was rejected")

    Returns a tuple of (is_stalled, last_log_line).

    Args:
        log_path: Path to the log file
        stall_threshold_minutes: Minutes of log inactivity to consider stalled
        terminal_error_markers: List of terminal error marker strings. If None, uses
            the default hardcoded list for backward compatibility.
    """
    if not log_path.exists():
        return False, None

    try:
        log_mtime = datetime.fromtimestamp(log_path.stat().st_mtime, tz=UTC)
        age = datetime.now(UTC) - log_mtime
        is_stalled_by_mtime = age > timedelta(minutes=stall_threshold_minutes)

        # Check for terminal error markers in the log
        last_log_line = None
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            lines = log_text.splitlines()
            if lines:
                last_log_line = lines[-1].strip()
        except OSError:
            last_log_line = None

        # Terminal error markers that indicate a dead agent regardless of mtime
        # Anchored to known-fatal shapes to avoid false positives from retry messages
        if terminal_error_markers is None:
            # Default hardcoded list for backward compatibility
            terminal_error_patterns = [
                "Error: A tool was rejected",
                "Error: Agent error:",  # Devin fatal prefix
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
    """Enumerate child PIDs of a given process.

    On POSIX: scans /proc to find processes with the given parent PID.
    On Windows: reads the same one-shot bulk ``ppid`` table the ancestor guard
    takes (``process_chain._optional_bulk_ppid_map`` — a single
    ``CreateToolhelp32Snapshot`` of the kernel parent link that
    ``Win32_Process.ParentProcessId`` also reports) and only falls back to
    the PowerShell CIM query (then wmic) when the platform ships no bulk
    table or the table read fails. Keeping ``kill_process_tree``'s per-kill
    enumeration off the PowerShell spawn removes a ~0.3 s floor whose
    latency swings to its 5 s subprocess timeout under host load (issues
    #2597, #3291).

    Returns a list of child PIDs (may be empty).
    """
    children = []

    if os.name == "nt":
        try:
            ppids = _optional_bulk_ppid_map()
        except Exception:
            # Best-effort enumeration — the CIM leg below remains the degrade.
            ppids = None
        if ppids is not None:
            return sorted(child for child, parent in ppids.items() if parent == pid)
        # Fallback: PowerShell CIM (primary) with wmic fallback
        try:
            # Try PowerShell CIM first (modern Windows 11+)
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
                # Parse output: extract PIDs (one per line)
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line and line.isdigit():
                        children.append(int(line))
            else:
                # Fallback to wmic if PowerShell not available
                if shutil.which("wmic"):
                    result = subprocess.run(
                        ["wmic", "process", "where", f"ParentProcessId={pid}", "get", "ProcessId"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        **no_console_window_kwargs(),
                    )
                    # Parse output: skip header line, extract PIDs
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
            # Best-effort enumeration - don't fail the kill if enumeration fails
            pass
    else:
        # POSIX: scan /proc to find children
        try:
            proc_path = Path("/proc")
            if not proc_path.exists():
                # macOS has no procfs (spec C2): read the ppid column from ps.
                return [row.pid for row in list_processes_ps()[0] if row.ppid == pid]

            for entry in proc_path.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat_path = entry / "stat"
                    if not stat_path.exists():
                        continue
                    stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
                    # Parse PPID (field 4 in /proc/<pid>/stat)
                    # Format: pid (comm) state ppid ...
                    _, _, after_paren = stat_text.rpartition(")")
                    fields = after_paren.strip().split()
                    if len(fields) >= 4:
                        ppid = int(fields[1])  # PPID is at index 1 after comm
                        if ppid == pid:
                            children.append(int(entry.name))
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            # Best-effort enumeration - don't fail the kill if enumeration fails
            pass

    return children


def get_process_start_time(pid: int) -> float | None:
    """Return the process start time as a Unix timestamp, or None if unavailable.

    Used to verify process identity and detect PID recycling. The value is
    resolved from the operating system, not from a cached sidecar, so it can be
    compared against a stored fingerprint to decide whether a PID still refers
    to the same process.
    """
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
        # No procfs on macOS (spec C2); psutil reads the kernel's start time.
        try:
            return psutil.Process(pid).create_time()
        except (psutil.Error, OSError):
            return None
    else:
        # POSIX: read /proc/<pid>/stat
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
                # Indeterminate: substituting 0 would return
                # ``time.time() + ticks/hz``, a value that drifts with the
                # wall clock and makes later start-time fingerprints
                # mismatch a live process (issue #2232).  ``None`` fails
                # open the way the pre-dedup copies did.
                return None
            boot_time = time.time() - uptime_seconds
            return boot_time + (starttime_ticks / tick_hz)
        except (OSError, ValueError, IndexError):
            return None


def is_pid_alive(pid: int, expected_start_time: float | None = None) -> bool:
    """Return True if ``pid`` is a live process and (optionally) start time matches.

    On Windows this uses ``OpenProcess`` + ``GetExitCodeProcess``; on POSIX it
    uses ``os.kill(pid, 0)``. When ``expected_start_time`` is provided, the
    current process start time is also fetched and compared against the stored
    fingerprint, returning False if the PID has been recycled.

    Indeterminate probes (e.g. a transient start-time query that returns
    ``None`` while the PID still appears to exist) are treated as ``True``.
    Reaping a live worker on a false-negative liveness signal is far worse than
    delaying a reap by one pass, so this function only returns ``False`` when it
    can prove the process is dead or has been recycled.

    The one exception is Windows ``ERROR_ACCESS_DENIED`` from ``OpenProcess``:
    that is fail-closed (``False``), not fail-open.  See the inline comment at
    the access-denied branch for the same-user invariant that justifies this.
    """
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
            # ``OpenProcess`` can fail because the PID does not exist (e.g.
            # ``ERROR_INVALID_PARAMETER`` -- definitive dead signal) or because
            # the process exists but we are denied access
            # (``ERROR_ACCESS_DENIED``).
            #
            # ACCESS_DENIED is fail-closed for worker liveness, not fail-open.
            # Every process the orchestrator launches is same-user and openable
            # with ``PROCESS_QUERY_LIMITED_INFORMATION`` -- that is the
            # load-bearing invariant.  A PID that returns ACCESS_DENIED is by
            # construction NOT one of our workers: it is a recycled PID that
            # landed on a protected/system process.  Treating it as alive would
            # pin the issue live-dispatched forever (dispatch counts it in
            # ``_issues_with_live_workers``), starve the salvage lane (issue
            # #1122), and prevent the dead-session reaper from ever classifying
            # the sidecar.  Returning ``False`` collapses the recycled-pid case
            # to dead, which is the correct answer for every caller (dispatch
            # slot counting, phantom classification, reviewer liveness via
            # ``_reviewer_pid_alive``, reaper lanes).  (issue #1371)
            return False
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if exit_code.value != _WIN_STILL_ACTIVE:
                    return False
                # Process is still active; fall through to the start-time
                # identity check below.
            # ``GetExitCodeProcess`` failed.  Fall through to the start-time
            # identity check below rather than declaring alive without
            # verifying identity (issue #1371 audit of indeterminate branches).
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Process exists but we cannot signal it.  Fall through to the
            # start-time identity check below rather than declaring alive
            # without verifying identity (issue #1371 audit of indeterminate
            # branches).
            pass
        except (OSError, ValueError):
            return False

    if expected_start_time is not None:
        current_start_time = get_process_start_time(pid)
        if current_start_time is None:
            # Could not verify identity.  Treat as indeterminate (alive) rather
            # than reaping a worker whose liveness probe merely failed
            # (issue #360 criterion #1 / issue #343).
            return True
        if abs(current_start_time - expected_start_time) > 1.0:
            # Start time mismatch - PID has been recycled
            return False

    return True


def _ancestor_guard_exempt_pids() -> frozenset[int]:
    """PID set the kill primitives must never terminate; never raises.

    ``orphan_sweep._self_ancestor_pids`` is already best-effort — a failed or
    empty snapshot degrades to ``{os.getpid()}`` internally. This wrapper is
    the second line of defense at the kill boundary: even an unforeseen
    raise there degrades to the bare self-pid guard (pre-#1842 semantics)
    instead of propagating out of ``kill_process_tree``/``kill_orphan_pid``,
    which would break the latter's documented never-raises contract and
    abort ``dead_worker_reap._sweep_orphan_processes_for_dead_sessions``
    mid-pass.
    """
    try:
        return _self_ancestor_pids()
    except Exception:
        logger.warning(
            "ancestor-pid lookup raised; kill guard degrades to self-pid only",
            exc_info=True,
        )
        return frozenset({os.getpid()})


def kill_process_tree(pid: int, expected_start_time: float | None = None) -> list[int]:
    """Kill a process and all its children (process tree).

    On Windows, uses taskkill /T /F to terminate the process tree; on POSIX,
    uses os.killpg to kill the process group.

    This is used to clean up stalled sessions where the wrapper PID is alive
    but the agent loop has died, leaving child processes holding resources.

    Args:
        pid: The process ID to kill.
        expected_start_time: The expected process start time (Unix timestamp in seconds).
            If provided, this function will re-verify the process identity immediately
            before killing to prevent PID recycling attacks. If the start time mismatch,
            the process is NOT killed and an empty list is returned.

    Returns:
        PIDs verified dead (root + enumerated children, each confirmed dead or
        individually reaped post-kill, issue #2059); empty list on failure.
    """
    killed_pids = []

    if pid <= 0:
        return killed_pids

    # Defense-in-depth (issues #627, #1842): never kill the calling process
    # or any of its ancestors. The fleet supervisor reaps stalled workers from
    # within its own process image, so ``os.getpid()`` here IS the supervisor.
    # A tree walk or ``killpg`` that reached the supervisor would terminate it
    # silently (exit=-1, no event, no alert) — exactly the #627 failure shape.
    # Exempt it explicitly by PID rather than by name matching: process names
    # are toothpick-brittle (every binary rename breaks them) and #608 shows
    # child enumeration is untrustworthy under load.
    #
    # #1842 widened the exemption from the bare self-PID to the caller's full
    # ancestor chain: on Windows ``taskkill /T /PID <ancestor>`` fells the
    # ancestor's whole subtree — which contains the caller — so a sweep-hit or
    # bogus ``pid`` naming any ancestor (uv, the pytest controller, the step's
    # pwsh) terminates this process mid-run too — the same signature as the
    # observed CI death (pytest controller gone, no traceback, no junit),
    # though #1842's root cause remains unproven. On POSIX the
    # existing ``pgid == os.getpgid(0)`` guard below still covers the
    # process-group shape; this PID-set check covers the direct case on both
    # platforms regardless of group boundaries.
    if pid in (exempt_pids := _ancestor_guard_exempt_pids()):
        # Refusals are logged, not silent: whether this guard ever fires is
        # the only telemetry that can confirm or refute the sweep-needle
        # hypothesis #1842 tracks.
        logger.warning(
            "kill_process_tree refused pid %d: target is this process or a caller ancestor",
            pid,
        )
        return killed_pids

    # Re-verify process identity via start time if provided
    if expected_start_time is not None:
        current_start_time = get_process_start_time(pid)

        # If we couldn't get current start time, conservatively don't kill
        if current_start_time is None:
            return killed_pids

        # Allow 1-second tolerance for unit conversion differences
        if abs(current_start_time - expected_start_time) > 1.0:
            # Start time mismatch - PID has been recycled
            return killed_pids

    child_starts = _enumerate_fingerprinted_children(pid)  # fingerprinted before killing

    try:
        if os.name == "nt":
            # Windows: use taskkill to terminate the process tree
            result = run_captured(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                cwd=Path.cwd(),
                timeout_seconds=10,
            )
            # taskkill returns 0 for success, 1 for "process not found" (which
            # is fine). But the return code is not a reliable kill signal under
            # load: taskkill can return codes outside (0, 1) even when it
            # successfully terminates the process (e.g., when the process is
            # already exiting, or under box contention). Without the liveness
            # fallback below, callers that retry on [] (and tests that assert
            # ``pid in killed``) see a phantom miss: the process is dead but
            # ``kill_process_tree`` reported []. Verify the process is actually
            # dead rather than trusting the return code alone.
            if result.returncode in (0, 1) or not is_pid_alive(pid):
                killed_pids.append(pid)
        else:
            # POSIX: kill the process group
            try:
                pgid = os.getpgid(pid)
                # Defense-in-depth: refuse to kill our own process group
                if pgid == os.getpgid(0):
                    # Would kill the orchestrator and all in-flight workers
                    return killed_pids
                os.killpg(pgid, 9)  # SIGKILL
                killed_pids.append(pid)
            except (ProcessLookupError, OSError):
                # Process may have already exited
                pass
    except Exception:
        # Best-effort kill - don't raise
        pass

    # Children are recorded only when verified dead; survivors get reaped,
    # phantoms refused (_reap_enumerated_children, issue #2059).
    if pid in killed_pids:
        killed_pids.extend(
            _reap_enumerated_children(pid, child_starts, exempt_pids, expected_start_time)
        )
    return killed_pids


def kill_orphan_pid(pid: int) -> None:
    """Best-effort kill of a single orphan PID, cross-platform.

    Mirrors the OS branch used by ``kill_process_tree``: ``taskkill`` on
    Windows, ``os.kill(SIGKILL)`` on POSIX. Never raises - callers treat this
    as best-effort and always record the PID as killed regardless of outcome.

    Hoisted here from ``workflow.py`` (issue #1264, W6 PR3, R6a) so that
    ``write_gate.py`` can wrap it as ``WriteGate.kill_process`` without
    importing ``workflow.py`` (that would create an import cycle, since
    ``workflow.py`` is ``write_gate.py``'s only production importer).

    Issue #1842: refuses to kill the caller's own ancestor chain
    (``_self_ancestor_pids`` via ``_ancestor_guard_exempt_pids``), same as
    ``kill_process_tree``. Orphan PIDs arrive from
    ``sweep_orphan_processes``'s CommandLine substring match, and a too-broad
    worktree needle legitimately matches the pytest/uv/pwsh ancestry above
    the caller — terminating it produces the mid-run controller death
    signature that issue tracks (controller gone, no traceback, no junit).
    """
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
        # Best-effort kill - don't fail if the kill attempt fails
        pass
