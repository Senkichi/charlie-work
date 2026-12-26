from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .process_utils import CpuPriority

TEE_SPLITTER_PATH = Path(__file__).with_name("tee_splitter.py")


@dataclass(frozen=True)
class TeeLaunchError:
    error: str


@dataclass(frozen=True)
class TeeLaunched:
    splitter: subprocess.Popen
    process: subprocess.Popen


def launch_tee(
    *,
    command: tuple[str, ...],
    cwd: str,
    prompt_path: Path,
    feed_stdin: bool,
    log_path: Path,
    events_path: Path,
    worker_env: Mapping[str, str],
) -> TeeLaunched | TeeLaunchError:
    from .claude_code import popen_worker

    try:
        for tee_dest in (log_path, events_path):
            tee_dest.open("w", encoding="utf-8").close()
    except OSError as exc:
        return TeeLaunchError(error=f"failed to create tee log files: {exc}")
    try:
        tee_splitter = popen_worker(
            (
                sys.executable,
                str(TEE_SPLITTER_PATH),
                str(log_path),
                str(events_path),
            ),
            priority=CpuPriority.BELOW_NORMAL,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=worker_env,
        )
    except OSError as exc:
        return TeeLaunchError(error=f"failed to launch tee splitter: {exc}")

    try:
        if feed_stdin:
            prompt_handle = prompt_path.open("r", encoding="utf-8")
            try:
                process = popen_worker(
                    command,
                    priority=CpuPriority.BELOW_NORMAL,
                    cwd=cwd,
                    stdin=prompt_handle,
                    stdout=tee_splitter.stdin,
                    stderr=subprocess.STDOUT,
                    env=worker_env,
                    start_new_session=(os.name != "nt"),
                )
            finally:
                prompt_handle.close()
        else:
            process = popen_worker(
                command,
                priority=CpuPriority.BELOW_NORMAL,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=tee_splitter.stdin,
                stderr=subprocess.STDOUT,
                env=worker_env,
                start_new_session=(os.name != "nt"),
            )
    except OSError:
        tee_splitter.stdin.close()
        raise

    tee_splitter.stdin.close()
    return TeeLaunched(splitter=tee_splitter, process=process)
