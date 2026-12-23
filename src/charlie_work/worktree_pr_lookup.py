from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .github import GitHubRunResult, WORKTREE_PR_HEAD_FIELDS


@runtime_checkable
class WorktreeCleanGH(Protocol):
    def run(
        self, args: list[str], *, json_output: bool = False, allow_failure: bool = False
    ) -> Any: ...


def _pr_number_for_head_branch(gh: WorktreeCleanGH, branch: str) -> tuple[int | None, str | None]:
    result = gh.run(
        ["pr", "list", "--head", branch, "--state", "all", "--json", WORKTREE_PR_HEAD_FIELDS],
        json_output=True,
        allow_failure=True,
    )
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
