"""``_wait_pid_dead`` must see an exited child of the test process as dead.

On POSIX an exited child stays a zombie until its parent reaps it, and
``process_utils.is_pid_alive`` (``os.kill(pid, 0)`` plus a start-time match)
reads a zombie as alive. The gate fixtures spawn suite runners as children of
the test process, so the wait helper has to reap before it probes. On Windows
there is no zombie state and these tests pass either way.
"""

from __future__ import annotations

import subprocess
import sys
import time

from _local_gate_async_fixtures import _wait_pid_dead
from charlie_work.process_utils import is_pid_alive


def _exited_unreaped_child() -> subprocess.Popen[bytes]:
    """Spawn a child that exits at once, and hold the Popen so nothing reaps it."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    deadline = time.monotonic() + 30
    # Give the child time to exit; never call wait()/poll(), which would reap it.
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if sys.platform == "win32" or _is_zombie(proc.pid):
            break
    return proc


def _is_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return sys.platform != "linux"


def test_wait_pid_dead_reaps_an_exited_child() -> None:
    proc = _exited_unreaped_child()
    # Returns instead of raising "still alive": the helper reaped the zombie.
    _wait_pid_dead(proc.pid, timeout_seconds=3)
    assert not is_pid_alive(proc.pid)


def test_wait_pid_dead_tolerates_a_pid_that_is_not_our_child() -> None:
    # ChildProcessError from the reap is swallowed; the probe decides.
    _wait_pid_dead(1 << 30, timeout_seconds=1)
