from __future__ import annotations

import os
from pathlib import Path

from .subprocess_runner import run_captured

_TOPLEVEL_TIMEOUT_SECONDS = 5


def _repo_is_toplevel(repo_root: Path, cache: dict[Path, bool] | None = None) -> bool:
    if cache is not None:
        cached = cache.get(repo_root)
        if cached is not None:
            return cached
    result = run_captured(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=repo_root,
        timeout_seconds=_TOPLEVEL_TIMEOUT_SECONDS,
    )
    if result.ok:
        try:
            toplevel = os.path.normcase(os.path.normpath(result.stdout.strip()))
            root = os.path.normcase(os.path.normpath(str(repo_root.resolve())))
            verdict = toplevel == root
        except OSError:
            verdict = False
    else:
        verdict = False
    if cache is not None:
        cache[repo_root] = verdict
    return verdict
