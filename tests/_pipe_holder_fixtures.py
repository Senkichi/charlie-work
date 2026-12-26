from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import psutil

_SLEEPER = "import time; print('r', flush=True); time.sleep(120)"
_PYTHON = getattr(sys, "_base_executable", sys.executable)
_ORPHAN_LAUNCHER = (
    "import subprocess, sys; "
    f"p = subprocess.Popen([{_PYTHON!r}, '-c', {_SLEEPER!r}], "
    "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
    "print(p.pid, flush=True)"
)
_SPAWN_ORPHAN_ATTEMPTS = 3
_PARENT_POLL_SECONDS = 2.0


def _spawn_orphan(orphans: list[psutil.Process], cwd: Path) -> psutil.Process:
    last_look = ""
    for _ in range(_SPAWN_ORPHAN_ATTEMPTS):
        launched = subprocess.run(
            [_PYTHON, "-c", _ORPHAN_LAUNCHER],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        try:
            orphan = psutil.Process(int(launched.stdout.strip()))
        except psutil.Error as err:
            last_look = f"the printed pid was already gone: {err!r}"
            continue
        if not orphan.is_running():
            last_look = f"pid {orphan.pid} not running: {orphan!r}"
            continue
        cmdline: list[str] = []
        try:
            cmdline = list(orphan.cmdline())
        except psutil.Error as err:
            last_look = f"pid {orphan.pid} unreadable: {err!r}"
            continue
        if not any(_SLEEPER in arg for arg in cmdline):
            last_look = (
                f"pid {orphan.pid} no longer names the sleeper code: {cmdline!r} ({orphan!r})"
            )
            continue
        deadline = time.monotonic() + _PARENT_POLL_SECONDS
        parent = orphan.parent()
        while parent is not None and time.monotonic() < deadline:
            time.sleep(0.05)
            parent = orphan.parent()
        if parent is None:
            orphans.append(orphan)
            return orphan
        last_look = f"orphan {orphan!r} claimed parent {parent!r}"
        try:
            orphan.kill()
        except psutil.Error:
            pass
    raise AssertionError(
        "positive control: the orphan's parent must be gone (the spawn raced "
        f"out from under the test {_SPAWN_ORPHAN_ATTEMPTS} times): {last_look}"
    )
