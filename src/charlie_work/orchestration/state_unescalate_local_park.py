from __future__ import annotations

from typing import Any

from charlie_work.local_lane import (
    LOCAL_PENDING_STATUS,
    branch_diff,
    branch_head_sha,
    is_local_pr_record,
    local_base_branch,
)
from charlie_work.local_work_park import publishes_pull_requests

_LOCAL_LANE_REENTRY_STATUSES = frozenset({LOCAL_PENDING_STATUS, "reviewing", "approved"})


def _local_finished_branch(
    self,
    issue_number: int,
    issue_entry: dict[str, Any],
    pr_entry: dict[str, Any] | None = None,
) -> str | None:
    if publishes_pull_requests(self.gh):
        return None
    branch = self._local_branch_for_issue(issue_number, issue_entry)
    if not branch and is_local_pr_record(pr_entry):
        branch = str(pr_entry.get("branch") or pr_entry.get("headRefName") or "")
    if not branch:
        return None
    base_branch = local_base_branch(self.repo_root) or "HEAD"
    if not branch_diff(self.repo_root, base_branch, branch):
        return None
    return branch


def _local_park_reentry_target(
    self,
    pr_number: int,
    pr_entry: dict[str, Any],
    *,
    pr_stuck: bool,
    pr_status_target: str | None,
) -> tuple[str | None, tuple[dict[str, Any], str] | None, str | None]:
    local_branch = str(pr_entry.get("branch") or pr_entry.get("headRefName") or "")
    record_head = branch_head_sha(self.repo_root, local_branch) if local_branch else None
    still_valid = self._still_valid_recorded_verdict(pr_number, record_head)
    if still_valid is not None and still_valid[0].get("decision") == "approved":
        return "approved", still_valid, record_head
    if (
        still_valid is not None
        or pr_stuck
        or pr_entry.get("status") not in _LOCAL_LANE_REENTRY_STATUSES
    ):
        return LOCAL_PENDING_STATUS, still_valid, record_head
    return pr_status_target, still_valid, record_head
