from __future__ import annotations

import os
from pathlib import Path

from ..subprocess_runner import RunResult, run_captured
from ..worktree import (
    _has_origin_remote,
    _resolve_default_branch_ref,
    _run_remote_captured,
    list_worktrees,
)
from . import Result
from .paths import done_check_path, tree_path

_TIMEOUT_SECONDS = 60

DONE_CHECK_TIMEOUT_SECONDS = 600


def _registered(tree: Path, repo_root: Path) -> bool:
    resolved = tree.resolve()
    for entry in list_worktrees(repo_root):
        listed = entry["worktree"]
        if tree.exists() and listed.exists():
            try:
                if os.path.samefile(str(tree), str(listed)):
                    return True
                continue
            except OSError:
                pass
        if listed.resolve() == resolved:
            return True
    return False


def _default_ref(repo_root: Path) -> str:
    ref = _resolve_default_branch_ref(repo_root)
    if ref == "HEAD":
        for candidate in ("main", "master"):
            probe = run_captured(
                ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}"],
                cwd=repo_root,
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            if probe.ok and probe.stdout.strip():
                return candidate
    return ref


def _live_default_ref(repo_root: Path) -> Result[str]:
    try:
        ref = _default_ref(repo_root)
    except RuntimeError as exc:
        return Result(error=f"tree: cannot resolve default branch: {exc}")
    if ref.startswith("origin/") and _has_origin_remote(repo_root):
        fetched = _run_remote_captured(
            ["git", "fetch", "origin", ref[len("origin/") :]], cwd=repo_root
        )
        if not fetched.ok:
            return Result(
                error=f"tree: git fetch origin {ref[len('origin/') :]} failed: "
                f"{fetched.error or fetched.stderr.strip()}"
            )
    return Result(value=ref)


def _remove_worktree(repo_root: Path, worktree: Path) -> str | None:
    removed = run_captured(
        ["git", "worktree", "remove", "--force", str(worktree)],
        cwd=repo_root,
        timeout_seconds=_TIMEOUT_SECONDS,
    )
    if not removed.ok or worktree.exists():
        return removed.error or removed.stderr.strip() or "directory still present"
    return None


def ensure_tree(foreman_root: Path, repo_root: Path) -> Result[Path]:
    try:
        tree = tree_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    resolved = _live_default_ref(repo_root)
    if not resolved.ok:
        return Result(error=resolved.error)
    ref = resolved.value
    if _registered(tree, repo_root):
        return Result(value=tree)
    if tree.exists():
        detail = _remove_worktree(repo_root, tree)
        if detail is not None:
            return Result(
                error=f"tree: stale directory at {tree} not removable by "
                f"git worktree remove: {detail}"
            )
    added = run_captured(
        ["git", "worktree", "add", "--detach", str(tree), ref],
        cwd=repo_root,
        timeout_seconds=_TIMEOUT_SECONDS,
    )
    if not added.ok:
        return Result(
            error=f"tree: git worktree add failed: {added.error or added.stderr.strip()}"
        )
    return Result(value=tree)


def sync_tree(foreman_root: Path, repo_root: Path) -> Result[Path]:
    try:
        tree = tree_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    if not _registered(tree, repo_root):
        return Result(error=f"tree: {tree} is not a registered worktree of {repo_root}")
    resolved = _live_default_ref(repo_root)
    if not resolved.ok:
        return Result(error=resolved.error)
    ref = resolved.value
    checkout = run_captured(
        ["git", "checkout", "--detach", ref],
        cwd=tree,
        timeout_seconds=_TIMEOUT_SECONDS,
    )
    if not checkout.ok:
        return Result(
            error=f"tree: git checkout --detach {ref} failed: "
            f"{checkout.error or checkout.stderr.strip()}"
        )
    return Result(value=tree)


def _output_tail(result: RunResult, *, lines: int = 8) -> str:
    text = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
    return "\n".join(text.splitlines()[-lines:])


def run_done_check(
    foreman_root: Path,
    repo_root: Path,
    argv: tuple[str, ...],
    *,
    timeout_seconds: int = DONE_CHECK_TIMEOUT_SECONDS,
) -> Result[RunResult]:
    try:
        worktree = done_check_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    resolved = _live_default_ref(repo_root)
    if not resolved.ok:
        return Result(error=resolved.error)
    ref = resolved.value
    if worktree.exists():
        detail = _remove_worktree(repo_root, worktree)
        if detail is not None:
            return Result(
                error=f"done_when.check: stale worktree at {worktree} not "
                f"removable by git worktree remove: {detail}"
            )
    added = run_captured(
        ["git", "worktree", "add", "--detach", str(worktree), ref],
        cwd=repo_root,
        timeout_seconds=_TIMEOUT_SECONDS,
    )
    if not added.ok:
        return Result(
            error=f"done_when.check: git worktree add failed: "
            f"{added.error or added.stderr.strip()}"
        )
    removal: str | None = None
    try:
        result = run_captured(list(argv), cwd=worktree, timeout_seconds=timeout_seconds)
    finally:
        removal = _remove_worktree(repo_root, worktree)
    if removal is not None:
        return Result(
            value=result,
            error=f"done_when.check ran (rc={result.returncode}) but its "
            f"worktree could not be removed: {removal}",
        )
    return Result(value=result)
