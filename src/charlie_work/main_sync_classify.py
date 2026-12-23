from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Literal

Action = Literal["none", "ff", "ref_update", "skip"]

SILENT_SKIP_REASONS = frozenset({"disabled", "no_origin", "not_primary", "excluded"})
ALARM_ON_SIGHT_REASONS = frozenset({"unrelated_history"})
INSTRUCTION_BASENAMES = frozenset({"CLAUDE.md", "AGENTS.md"})


@dataclass(frozen=True)
class CheckoutState:
    default_branch: str
    current_branch: str | None
    local_sha: str
    origin_sha: str
    merge_base: str | None
    ahead: int
    behind: int
    operation_in_progress: str | None = None
    index_locked: bool = False
    default_checked_out_elsewhere: bool = False
    dirty_tracked: tuple[str, ...] = ()
    untracked: tuple[str, ...] = ()
    incoming_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncDecision:
    action: Action
    reason: str | None = None
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class IncomingCommit:
    sha: str
    paths: tuple[str, ...]


def classify(state: CheckoutState) -> SyncDecision:
    if state.local_sha == state.origin_sha:
        return SyncDecision("none")
    if state.operation_in_progress:
        return SyncDecision("skip", state.operation_in_progress)
    if state.index_locked:
        return SyncDecision("skip", "index_locked")
    if state.current_branch is None:
        return SyncDecision("skip", "detached_head")
    if state.merge_base is None:
        return SyncDecision("skip", "unrelated_history")
    if state.ahead > 0:
        return SyncDecision("skip", "diverged")
    if state.current_branch != state.default_branch:
        if state.default_checked_out_elsewhere:
            return SyncDecision("skip", "checked_out_elsewhere")
        return SyncDecision("ref_update")
    blockers = (set(state.dirty_tracked) | set(state.untracked)) & set(state.incoming_paths)
    if blockers:
        return SyncDecision("skip", "blocked", tuple(sorted(blockers)))
    return SyncDecision("ff")


def split_at_first_touch(
    commits: Sequence[IncomingCommit], patterns: Sequence[str]
) -> tuple[str | None, bool]:
    for index, commit in enumerate(commits):
        if not patterns or any(fnmatchcase(p, pat) for p in commit.paths for pat in patterns):
            return (commits[index - 1].sha if index else None), True
    return None, False


def instruction_paths(paths: Iterable[str]) -> tuple[str, ...]:
    def is_instruction(path: str) -> bool:
        parts = path.split("/")
        return parts[-1] in INSTRUCTION_BASENAMES or ".claude" in parts[:-1]

    return tuple(sorted({p for p in paths if is_instruction(p)}))
