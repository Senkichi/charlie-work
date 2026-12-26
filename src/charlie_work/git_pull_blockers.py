from __future__ import annotations

from collections.abc import Callable

from .subprocess_runner import RunResult

GitRunner = Callable[[list[str]], RunResult]


def _split_z(payload: str) -> set[str]:
    return {entry for entry in payload.split("\0") if entry}


def untracked_paths_shadowing_ref(run_git: GitRunner, ref: str) -> tuple[str, ...]:
    others = run_git(
        ["git", "-c", "core.quotePath=off", "ls-files", "--others", "--exclude-standard", "-z"]
    )
    tracked = run_git(
        ["git", "-c", "core.quotePath=off", "ls-tree", "-r", "--name-only", "-z", ref]
    )
    if not others.ok or not tracked.ok:
        return ()
    return tuple(sorted(_split_z(others.stdout) & _split_z(tracked.stdout)))


def modified_paths_overwritten_by_ref(run_git: GitRunner, ref: str) -> tuple[str, ...]:
    base_result = run_git(["git", "merge-base", "HEAD", ref])
    if not base_result.ok:
        return ()
    merge_base = base_result.stdout.strip()
    if not merge_base:
        return ()
    dirty = run_git(
        ["git", "-c", "core.quotePath=off", "diff", "--name-only", "--diff-filter=M", "-z", "HEAD"]
    )
    incoming = run_git(
        ["git", "-c", "core.quotePath=off", "diff", "--name-only", "-z", merge_base, ref]
    )
    if not dirty.ok or not incoming.ok:
        return ()
    return tuple(sorted(_split_z(dirty.stdout) & _split_z(incoming.stdout)))
