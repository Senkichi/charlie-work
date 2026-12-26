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
