from __future__ import annotations

import logging
from pathlib import Path

from .subprocess_runner import run_captured


def resolve_base_branch_name(repo_root: Path, base_ref: str) -> str:
    from .worktree import _DEFAULT_TIMEOUT_SECONDS, _resolve_default_branch_ref

    if base_ref.startswith("refs/remotes/origin/"):
        return base_ref[len("refs/remotes/origin/") :]
    if base_ref.startswith("refs/heads/"):
        return base_ref[len("refs/heads/") :]
    if base_ref.startswith("origin/"):
        return base_ref[len("origin/") :]
    if base_ref == "HEAD":
        current_branch = run_captured(
            ["git", "branch", "--show-current"],
            cwd=repo_root,
            timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
        )
        if current_branch.ok and current_branch.stdout.strip():
            return current_branch.stdout.strip()
    try:
        default_ref = _resolve_default_branch_ref(repo_root)
    except RuntimeError as exc:
        logging.getLogger(__name__).warning(
            "resolve_base_branch_name: could not derive default branch from repo "
            "at %s (base_ref=%r): %s; falling back to hardcoded 'main'.",
            repo_root,
            base_ref,
            exc,
        )
        return "main"
    if default_ref.startswith("origin/"):
        derived = default_ref[len("origin/") :]
        if derived:
            return derived
    logging.getLogger(__name__).warning(
        "resolve_base_branch_name: could not derive default branch from repo "
        "at %s (base_ref=%r); falling back to hardcoded 'main'.",
        repo_root,
        base_ref,
    )
    return "main"
