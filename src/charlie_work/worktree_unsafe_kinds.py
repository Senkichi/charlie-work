from __future__ import annotations

from .non_worker_product import UNCOMMITTED_WORK_REASON_PREFIX

WORKTREE_UNSAFE_KIND_SHIM_DIRT = "worktree_unsafe_shim_dirt"
WORKTREE_UNSAFE_KIND_LOCAL_COMMITS = "worktree_unsafe_local_commits"
WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK = "worktree_unsafe_uncommitted_work"
WORKTREE_UNSAFE_KINDS: frozenset[str] = frozenset(
    {
        WORKTREE_UNSAFE_KIND_SHIM_DIRT,
        WORKTREE_UNSAFE_KIND_LOCAL_COMMITS,
        WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK,
    }
)


def _worktree_unsafe_kind_from_reason(reason: str) -> str:
    if UNCOMMITTED_WORK_REASON_PREFIX in reason:
        return WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK
    if "local commit" in reason:
        return WORKTREE_UNSAFE_KIND_LOCAL_COMMITS
    if "uncommitted modifications" in reason:
        return WORKTREE_UNSAFE_KIND_SHIM_DIRT
    return WORKTREE_UNSAFE_KIND_LOCAL_COMMITS
