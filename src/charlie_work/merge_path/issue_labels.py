from __future__ import annotations

from typing import Any

from ..github import GitHubError, label_names


def open_issue_labels(gh: Any, issue_number: int) -> set[str] | None:
    try:
        listed = gh.issue_list(state="open")
    except (GitHubError, ValueError):
        return None
    if not isinstance(listed, list):
        return None
    for issue in listed:
        if isinstance(issue, dict) and issue.get("number") == issue_number and "labels" in issue:
            return label_names(issue)
    return None
