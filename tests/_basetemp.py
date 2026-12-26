"""Short pytest basetemp root for Windows (issue #3271).

Under a deep checkout (worker worktrees) pytest's default
``pytest-of-<user>/pytest-N/<test-name>`` nesting pushes salvage-test paths
past what git accepts (``fatal: '$GIT_DIR' too big``), so the conftest's
single ``pytest_configure`` redirects ``config.option.basetemp`` to a short
mkdtemp'd root whenever no ``--basetemp`` was given (xdist workers always
get one, so the hook fires on the coordinator and serial runs only).

The short root must sit on the SAME volume as ``tempfile.gettempdir()``
(the fleet I/O volume, excluded from real-time AV scanning). The first
version of this hook redirected to ``%LOCALAPPDATA%\\Temp`` -- which is
scanned on every write and measured ~10x slower on the lock/rename churn
``test_status_concurrent_writer_no_quarantine`` performs (issue #3271:
1.0s baseline -> 2.4s). ``<drive>:\\pt<rand>`` is shorter than
``%LOCALAPPDATA%\\Temp\\t<rand>`` anyway, so the worktree-path budget the
hook exists for improves too. A drive root that rejects writes (``C:\\``
without elevation on a dev box) falls back to LOCALAPPDATA, the original
behaviour.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest


def shorten_windows_basetemp(config: pytest.Config) -> Path | None:
    """Redirect ``config.option.basetemp`` to a short dir; return it (or ``None``).

    ``None`` means no redirect happened (non-Windows host or an explicit
    ``--basetemp``); the caller owns the returned dir's lifetime
    (``pytest_unconfigure`` removes it).
    """
    if os.name != "nt" or config.option.basetemp is not None:
        return None
    anchor = Path(tempfile.gettempdir()).anchor
    if anchor:
        try:
            base = Path(tempfile.mkdtemp(prefix="pt", dir=anchor))
            config.option.basetemp = str(base)
            return base
        except OSError:
            # Drive root not writable — use the original LOCALAPPDATA root.
            pass
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "Temp"
    base = Path(tempfile.mkdtemp(prefix="t", dir=root if root.is_dir() else None))
    config.option.basetemp = str(base)
    return base
