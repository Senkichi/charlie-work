from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .safe_ref import require_valid_sha
from .subprocess_runner import run_captured

if TYPE_CHECKING:
    from .worktree import WorktreeInfo


def _review_checkout_path(checkouts_root: Path, pr_number: int) -> Path:
    return checkouts_root / f"pr-{pr_number}"


def review_checkout_kwargs(
    reviews_dir: Path,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> dict[str, Path]:
    kwargs: dict[str, Path] = {}
    if review_checkouts is not None and review_checkouts != reviews_dir:
        kwargs["review_checkouts"] = review_checkouts
    if legacy_review_checkouts is not None and legacy_review_checkouts != (
        review_checkouts or reviews_dir
    ):
        kwargs["legacy_review_checkouts"] = legacy_review_checkouts
    return kwargs


def create_review_checkout(
    repo_root: Path,
    pr_number: int,
    head_sha: str,
    *,
    reviews_dir: Path,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> WorktreeInfo:
    from .worktree import (
        WorktreeInfo,
        _commit_exists_locally,
        _DEFAULT_TIMEOUT_SECONDS,
        _has_origin_remote,
        _run_remote_captured,
    )

    if not head_sha:
        raise ValueError(
            f"create_review_checkout requires a non-empty head_sha for PR #{pr_number}"
        )
    head_sha = require_valid_sha(head_sha, context="create_review_checkout head_sha")

    target_dir = review_checkouts if review_checkouts is not None else reviews_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    checkout_path = _review_checkout_path(target_dir, pr_number)

    remove_review_checkout(
        repo_root,
        pr_number,
        reviews_dir=target_dir,
        **review_checkout_kwargs(target_dir, legacy_review_checkouts=legacy_review_checkouts),
    )

    if _has_origin_remote(repo_root) and not _commit_exists_locally(repo_root, head_sha):
        fetch_result = _run_remote_captured(
            ["git", "fetch", "origin", head_sha],
            cwd=repo_root,
        )
        if not fetch_result.ok:
            _run_remote_captured(
                ["git", "fetch", "origin", f"refs/pull/{pr_number}/head"],
                cwd=repo_root,
            )
            if not _commit_exists_locally(repo_root, head_sha):
                raise RuntimeError(
                    f"[git fetch origin {head_sha}] Failed to fetch head_sha {head_sha!r} "
                    f"for PR #{pr_number} review checkout: "
                    f"{fetch_result.error or fetch_result.stderr}"
                )

    result = run_captured(
        ["git", "worktree", "add", "--detach", str(checkout_path), head_sha],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        raise RuntimeError(
            f"git worktree add --detach failed for PR #{pr_number} review checkout at "
            f"{head_sha!r}: {result.error or result.stderr}"
        )

    return WorktreeInfo(path=checkout_path, branch=head_sha, venv_junction=None)


def remove_review_checkout(
    repo_root: Path,
    pr_number: int,
    *,
    reviews_dir: Path,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> bool:
    from .worktree import list_worktrees, remove_worktree

    active_root = review_checkouts if review_checkouts is not None else reviews_dir
    candidates = [_review_checkout_path(active_root, pr_number)]
    if legacy_review_checkouts is not None:
        legacy_path = _review_checkout_path(legacy_review_checkouts, pr_number)
        if legacy_path != candidates[0]:
            candidates.append(legacy_path)

    existing_worktrees = list_worktrees(repo_root)
    registered_paths = {Path(wt["worktree"]) for wt in existing_worktrees}
    ok = True
    for checkout_path in candidates:
        if checkout_path not in registered_paths and not checkout_path.exists():
            continue
        ok = remove_worktree(repo_root, checkout_path, force=True, branch=None) and ok
    return ok
