from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Protocol, runtime_checkable

from .process_chain import ancestor_chain_pids, proc_rows, win32_ancestor_rows
from .subprocess_runner import no_console_window_kwargs

logger = logging.getLogger(__name__)

_MAX_CHAIN_DEPTH = 4096

_LIST_PROCESSES_TIMEOUT_SECONDS = 60

_LIST_PROCESSES_ATTEMPTS = 2


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    ppid: int
    name: str
    command_line: str
    created: float | None = None


@runtime_checkable
class ProcessLister(Protocol):
    def __call__(self) -> tuple[Sequence[ProcessInfo], str | None]: ...


@dataclass(frozen=True)
class QuiesceReport:
    ok: bool
    matched: tuple[ProcessInfo, ...]
    excluded_pids: frozenset[int]
    summary: str
    invalid_patterns: tuple[str, ...] = field(default_factory=tuple)


def self_process_chain(pid: int, processes: Sequence[ProcessInfo]) -> frozenset[int]:
    return frozenset(ancestor_chain_pids(pid, proc_rows(processes), max_hops=_MAX_CHAIN_DEPTH))


def _compile_patterns(patterns: Sequence[str]) -> tuple[list[re.Pattern[str]], tuple[str, ...]]:
    compiled: list[re.Pattern[str]] = []
    invalid: list[str] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error:
            invalid.append(pattern)
    return compiled, tuple(invalid)


def _build_summary(
    *,
    ok: bool,
    matched: Sequence[ProcessInfo],
    excluded_pids: frozenset[int],
    invalid_patterns: Sequence[str],
    compiled_count: int,
) -> str:
    lines: list[str] = []
    if ok:
        lines.append(
            f"quiescent: no process command line matched (excluded {len(excluded_pids)} "
            "self/ancestor pid(s))"
        )
    elif matched:
        lines.append(f"NOT quiescent: {len(matched)} matching process(es):")
        for proc in matched:
            lines.append(
                f"  pid={proc.pid} ppid={proc.ppid} name={proc.name!r} "
                f"command_line={proc.command_line!r}"
            )
    elif compiled_count == 0:
        lines.append(
            "NOT quiescent: no usable pattern (0 patterns compiled) -- "
            "quiescence cannot be established"
        )
    else:
        lines.append(
            "NOT quiescent: pattern set narrowed by invalid pattern(s) -- "
            "quiescence cannot be established"
        )
    if invalid_patterns:
        lines.append(f"invalid pattern(s) skipped (never matched): {list(invalid_patterns)!r}")
    return "\n".join(lines)


def assert_quiescent(
    *,
    patterns: Sequence[str],
    processes: Sequence[ProcessInfo],
    self_pid: int,
) -> QuiesceReport:
    excluded = self_process_chain(self_pid, processes)
    compiled, invalid_patterns = _compile_patterns(patterns)

    matched: list[ProcessInfo] = []
    for proc in processes:
        if proc.pid in excluded:
            continue
        if any(rx.search(proc.command_line) for rx in compiled):
            matched.append(proc)

    ok = bool(compiled) and not invalid_patterns and not matched
    summary = _build_summary(
        ok=ok,
        matched=matched,
        excluded_pids=excluded,
        invalid_patterns=invalid_patterns,
        compiled_count=len(compiled),
    )
    return QuiesceReport(
        ok=ok,
        matched=tuple(matched),
        excluded_pids=excluded,
        summary=summary,
        invalid_patterns=invalid_patterns,
    )


def list_processes() -> tuple[Sequence[ProcessInfo], str | None]:
    if sys.platform != "win32":
        return (), "list_processes is only implemented for win32"

    if not shutil.which("powershell"):
        return (), "powershell executable not found on PATH"

    last_timeout_error: str | None = None
    result: subprocess.CompletedProcess[str] | None = None
    for _ in range(_LIST_PROCESSES_ATTEMPTS):
        try:
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                    "Get-CimInstance Win32_Process | "
                    "Select-Object ProcessId, ParentProcessId, Name, CommandLine | "
                    "ConvertTo-Json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_LIST_PROCESSES_TIMEOUT_SECONDS,
                **no_console_window_kwargs(),
            )
            break
        except subprocess.TimeoutExpired as exc:
            last_timeout_error = f"powershell invocation failed: {exc}"
        except (subprocess.SubprocessError, OSError) as exc:
            return (), f"powershell invocation failed: {exc}"
    if result is None:
        return (), last_timeout_error or "powershell invocation failed"

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        return (), f"powershell exited {result.returncode}: {stderr}"

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return (), f"could not parse powershell output as JSON: {exc}"

    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return (), "powershell output was not a JSON array"

    processes: list[ProcessInfo] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        try:
            pid = int(entry["ProcessId"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            ppid = int(entry.get("ParentProcessId") or 0)
        except (TypeError, ValueError):
            ppid = 0
        processes.append(
            ProcessInfo(
                pid=pid,
                ppid=ppid,
                name=str(entry.get("Name") or ""),
                command_line=str(entry.get("CommandLine") or ""),
            )
        )

    if processes:
        created_by_pid = win32_ancestor_rows(os.getpid())
        if created_by_pid:
            processes = [
                replace(proc, created=created_by_pid[proc.pid].created)
                if proc.pid in created_by_pid
                else proc
                for proc in processes
            ]
        else:
            logger.warning(
                "process creation-time snapshot unavailable; the "
                "recycled-parent guard in self_process_chain degrades to "
                "trusting bare ppids"
            )
    return tuple(processes), None


def check_quiescence(
    *,
    patterns: Sequence[str],
    self_pid: int | None = None,
    lister: ProcessLister = list_processes,
) -> QuiesceReport:
    resolved_self_pid = self_pid if self_pid is not None else os.getpid()
    processes, error = lister()
    if error is not None:
        return QuiesceReport(
            ok=False,
            matched=(),
            excluded_pids=frozenset(),
            summary=f"process listing failed, failing closed (not quiescent): {error}",
        )
    return assert_quiescent(patterns=patterns, processes=processes, self_pid=resolved_self_pid)
