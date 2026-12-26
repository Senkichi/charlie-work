"""Managed branch-worktree path construction.

The managed destination is derived only from the branch name and configured
worktrees root. Registration-aware lookup stays in ``worktree.py``; this module
is the pure naming leaf shared by creation and pre-add fallback paths.
"""

from __future__ import annotations

import re
from pathlib import Path


def _slugify(value: str, *, max_length: int = 80) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug[:max_length].rstrip("-") or "worktree"


def managed_worktree_path_for_branch(branch: str, worktrees_dir: Path) -> Path:
    """The managed path a branch worktree would occupy when none is registered."""
    return worktrees_dir / _slugify(branch)
