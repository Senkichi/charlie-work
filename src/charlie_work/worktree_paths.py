from __future__ import annotations

import re
from pathlib import Path


def _slugify(value: str, *, max_length: int = 80) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug[:max_length].rstrip("-") or "worktree"


def managed_worktree_path_for_branch(branch: str, worktrees_dir: Path) -> Path:
    return worktrees_dir / _slugify(branch)
