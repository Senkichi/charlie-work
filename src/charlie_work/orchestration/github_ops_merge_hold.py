from __future__ import annotations

import charlie_work.workflow as _wf
from typing import Any
from charlie_work.github import GitHubError, label_names


def _human_merge_hold_check(self, issue_number: int | None) -> tuple[bool, bool]:
    if not self.config.dispatch.human_merge_labels or issue_number is None:
        return (False, False)
    try:
        _hm_issue = self.gh.issue_view(issue_number)
    except (GitHubError, ValueError):
        return (False, True)
    if not isinstance(_hm_issue, dict) or "labels" not in _hm_issue:
        return (False, True)
    _hm_labels = label_names(_hm_issue)
    human_merge_hold = bool(set(self.config.dispatch.human_merge_labels) & _hm_labels)
    return (human_merge_hold, False)


def _pr_bound_issue_has_human_merge_label(self, pr: dict[str, Any], branch_prefix: str) -> bool:
    issue_number = _wf.linked_issue_number(
        pr,
        is_cross_repository=pr.get("isCrossRepository"),
        branch_prefix=branch_prefix,
    )
    if issue_number is None:
        return False
    try:
        issue = self.gh.issue_view(issue_number)
    except (GitHubError, ValueError):
        return False
    if not isinstance(issue, dict) or "labels" not in issue:
        return False
    return bool(set(self.config.dispatch.human_merge_labels) & label_names(issue))
