from __future__ import annotations

import charlie_work.workflow as _wf
from typing import Any
from charlie_work.github import label_names


def _summarize_issue(self, issue: dict[str, Any]) -> dict[str, Any]:
    declared_blockers, open_blockers = self._get_open_blockers(issue)
    return {
        "number": issue.get("number"),
        "title": issue.get("title"),
        "url": issue.get("url"),
        "labels": sorted(label_names(issue)),
        "dispatchable": self._is_dispatchable(issue),
        "dependencies": {
            "declared": declared_blockers,
            "open": open_blockers,
        },
    }


def _summarize_pr(self, pr: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": pr.get("number"),
        "title": pr.get("title"),
        "url": pr.get("url"),
        "issue_number": _wf.linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
        ),
        "head": pr.get("headRefName"),
        "is_draft": pr.get("isDraft"),
        "reviewDecision": pr.get("reviewDecision"),
    }


def _mention_rearmed_issue_numbers(
    self,
    mention_only: set[int],
    issues: list[dict[str, Any]],
    state: dict[str, Any],
    already_flagged: set[int],
) -> tuple[set[int], list[int]]:
    issue_labels_by_number = {int(issue["number"]): label_names(issue) for issue in issues}
    rearmed: set[int] = set()
    newly_detected: list[int] = []
    for issue_number in mention_only:
        if issue_number not in already_flagged:
            continue
        entry = state.get("issues", {}).get(str(issue_number), {})
        if not isinstance(entry, dict):
            continue
        if entry.get("mention_rearmed_at"):
            rearmed.add(issue_number)
            continue
        if self.config.labels.human_needed not in issue_labels_by_number.get(issue_number, set()):
            rearmed.add(issue_number)
            newly_detected.append(issue_number)
    return rearmed, newly_detected
