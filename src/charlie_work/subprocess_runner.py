from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
_CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
_STARTF_USESHOWWINDOW = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
_SW_HIDE = getattr(subprocess, "SW_HIDE", 0)


class _SpawnKwargs(TypedDict, total=False):
    creationflags: int
    startupinfo: Any


def no_console_window_kwargs(extra_creationflags: int = 0) -> _SpawnKwargs:
    if sys.platform != "win32" or not _CREATE_NO_WINDOW:
        return {}
    if extra_creationflags & _DETACHED_PROCESS:
        return {"creationflags": extra_creationflags}
    return {"creationflags": extra_creationflags | _CREATE_NO_WINDOW}


def hidden_console_kwargs(extra_creationflags: int = 0) -> _SpawnKwargs:
    if sys.platform != "win32" or not _CREATE_NEW_CONSOLE:
        return {}
    forbidden = extra_creationflags & (_CREATE_NO_WINDOW | _DETACHED_PROCESS)
    if forbidden:
        raise ValueError(
            f"CREATE_NEW_CONSOLE cannot be combined with mutually-exclusive "
            f"console modes (CREATE_NO_WINDOW, DETACHED_PROCESS); got {forbidden:#x}"
        )
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= _STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = _SW_HIDE
    return {
        "creationflags": extra_creationflags | _CREATE_NEW_CONSOLE,
        "startupinfo": startupinfo,
    }


_NPM_SHIM_EXE_PATTERN = re.compile(r'"%dp0%\\([^"]+\.exe)"', re.IGNORECASE)


def resolve_cli_binary(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        return name
    if os.name != "nt" or not path.lower().endswith((".cmd", ".bat")):
        return path
    try:
        shim_text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return path
    match = _NPM_SHIM_EXE_PATTERN.search(shim_text)
    if match is None:
        return path
    exe_path = Path(os.path.normpath(Path(path).parent / match.group(1)))
    return str(exe_path) if exe_path.exists() else path


@dataclass(frozen=True)
class RunResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.error is None


def command_failure_message(command: list[str], result: RunResult, fallback: str) -> str:
    detail = (result.stderr or "").strip() or (result.error or "").strip() or fallback
    return f"{' '.join(command)}: {detail}"


def _as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value) if value else ""


_NON_INTERACTIVE_ENV: dict[str, str] = {"GIT_ASK_YESNO": "false", "GIT_TERMINAL_PROMPT": "0"}

_POST_KILL_DRAIN_SECONDS = 5


def _kill_tree_and_drain(proc: subprocess.Popen[str]) -> tuple[str, str]:
    from .process_utils import kill_process_tree

    try:
        kill_process_tree(proc.pid)
    except Exception:  # noqa: BLE001 - best-effort; the direct kill below still runs
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        stdout, stderr = proc.communicate(timeout=_POST_KILL_DRAIN_SECONDS)
        return stdout or "", stderr or ""
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        partial = (
            (_as_text(exc.stdout), _as_text(exc.stderr))
            if isinstance(exc, subprocess.TimeoutExpired)
            else ("", "")
        )
    threading.Thread(
        target=_close_pipes, args=(proc,), daemon=True, name=f"run-captured-close-{proc.pid}"
    ).start()
    return partial


def _close_pipes(proc: subprocess.Popen[str]) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except (OSError, ValueError):
            pass


def run_captured(
    command: list[str] | str,
    *,
    cwd: Path | str | None,
    timeout_seconds: int,
    shell: bool = False,
    stdin: str | None = None,
    extra_env: dict[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> RunResult:
    env = {
        **(os.environ if base_env is None else base_env),
        **_NON_INTERACTIVE_ENV,
        **(extra_env or {}),
    }
    session_kwargs = {"start_new_session": True} if os.name != "nt" else {}
    try:
        proc = subprocess.Popen(
            command,
            cwd=None if cwd is None else str(cwd),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=shell,
            env=env,
            **session_kwargs,
            **hidden_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return RunResult(returncode=None, stdout="", stderr="", error=str(exc))
    try:
        stdout, stderr = proc.communicate(input=stdin, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        stdout, stderr = _kill_tree_and_drain(proc)
        return RunResult(
            returncode=None,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
            error=f"command timed out after {timeout_seconds}s",
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        _kill_tree_and_drain(proc)
        return RunResult(returncode=None, stdout="", stderr="", error=str(exc))
    returncode = proc.returncode
    return RunResult(
        returncode=returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        error=None if returncode == 0 else f"command exited {returncode}",
    )
