from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import OrchestratorConfig
from .github import GitHubLike
from .worktree import salvage_branch_empty_diff, salvage_branch_reachable_from_main

REASON_ISSUE_CLOSED = "issue_closed"
REASON_PR_MERGED = "pr_merged"
REASON_EMPTY_DIFF = "empty_diff"
REASON_COMMITS_REACHABLE = "commits_reachable"

SKIP_EVENT_ALREADY_LANDED = "salvage_skipped_already_landed"
SKIP_EVENT_SUPERSEDED = "salvage_skipped_superseded"


def salvage_skip_event_kind(reason: str | None) -> str:
    if reason == REASON_COMMITS_REACHABLE:
        return SKIP_EVENT_SUPERSEDED
    return SKIP_EVENT_ALREADY_LANDED


def check_salvage_superseded(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path,
    branch: str,
    base_ref: str,
    issue_number: int,
    issue: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    if issue is None:
        try:
            issue = gh.issue_view(issue_number)
        except Exception:
            issue = None
    if issue is not None and str(issue.get("state") or "").upper() == "CLOSED":
        return True, REASON_ISSUE_CLOSED

    merged = gh.merged_prs_for_issue(issue_number, config.dispatch.branch_prefix)
    if getattr(merged, "ok", True) and len(merged) > 0:
        return True, REASON_PR_MERGED

    if salvage_branch_empty_diff(repo_root, branch, base_ref):
        return True, REASON_EMPTY_DIFF

    if salvage_branch_reachable_from_main(repo_root, branch, base_ref):
        return True, REASON_COMMITS_REACHABLE

    return False, None
