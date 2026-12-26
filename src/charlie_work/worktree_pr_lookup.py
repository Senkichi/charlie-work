"""Head-branch PR discovery for the ``clean_worktrees`` lane (issue #1713).

Extracted from ``worktree.py`` under the file-size ratchet (issue #1442):
new code must not land in the over-cap monolith, so the fallback lookup --
and the ``WorktreeCleanGH`` protocol both it and ``clean_worktrees`` type
their ``gh`` parameter against -- lives here and is re-imported by
``worktree.py``.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .github import GitHubRunResult


@runtime_checkable
class WorktreeCleanGH(Protocol):
    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult: ...

    def pr_merge_state(self, pr_number: int) -> GitHubRunResult: ...

    def issue_state(self, issue_number: int) -> GitHubRunResult: ...


def _pr_number_for_head_branch(gh: WorktreeCleanGH, branch: str) -> tuple[int | None, str | None]:
    result = gh.pr_numbers_for_head(branch)
    if not (isinstance(result, GitHubRunResult) and result.ok):
        error = result.error if isinstance(result, GitHubRunResult) else "unknown"
        return None, f"head-branch PR lookup failed: {error}"
    if not isinstance(result.value, list):
        # e.g. gh exited 0 with empty stdout: cannot distinguish an empty
        # result from an unreadable one (same ambiguity github.py's
        # allow_failure=False path calls out) -- treat as lookup failure,
        # never as "zero matches".
        return None, "head-branch PR lookup returned no usable list"
    entries = result.value
    if not entries:
        return None, "no PR found for head branch"
    if len(entries) == 1:
        number = entries[0].get("number") if isinstance(entries[0], dict) else None
        if isinstance(number, int):
            return number, None
        return None, "the head-branch PR entry has no number field"
    return None, f"{len(entries)} PRs share head branch; cannot pick one"
