from __future__ import annotations

from typing import Any


def _rework_candidate_conflict_blocked(self, pr_data: dict[str, Any], pr_number: int) -> bool:
    if self._is_merge_conflict(pr_data):
        return True
    live_mergeable = str(pr_data.get("mergeable") or "").upper()
    if live_mergeable not in ("MERGEABLE", "CONFLICTING"):
        fresh_pr = self.gh.pr_view(pr_number)
        if fresh_pr and self._is_merge_conflict(fresh_pr):
            return True
    return False


def _request_no_op_rework_repair(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    *,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    summary = (
        "The previous rework cycle produced no actual content change (the diff or head "
        "matches the last request_changes verdict). Check the branch worktree for "
        "unpushed commits and push the real fix, or explain in the PR body why no "
        "further change was needed."
    )
    return self._route_to_rework(
        pr,
        issue_number,
        decision,
        summary,
        "no_op_rework_repair_requested",
        extra_state=extra_state,
    )


def _request_cross_pr_revert_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    reason: str,
) -> dict[str, Any] | None:
    summary = (
        f"{reason}. Remove the revert commit (or the merge+revert pair) from the PR "
        "history, or add an explicit 'allow-revert: <reason>' line to the PR body if the "
        "revert is intentional. Then push the corrected branch and re-request review."
    )
    return self._route_to_rework(
        pr, issue_number, decision, summary, "cross_pr_revert_rework_requested"
    )
