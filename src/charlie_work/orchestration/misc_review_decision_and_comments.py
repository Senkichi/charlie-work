from __future__ import annotations

from typing import Any

from charlie_work.github import defang_closing_keywords
from charlie_work.issue_comments import render_issue_comments
from charlie_work.review_decision import resolve_decision_payload


def _review_decision(self, pr_number: int) -> dict[str, Any]:
    pr_dir = self.paths.prs / f"pr-{pr_number}"
    return resolve_decision_payload(pr_dir)


def _render_issue_comments(self, issue: dict[str, Any]) -> str:
    dispatch = self.config.dispatch
    return render_issue_comments(
        issue.get("comments"),
        included_associations=dispatch.worker_prompt_comment_associations,
        excluded_authors=dispatch.worker_prompt_excluded_comment_authors,
        max_comments=dispatch.worker_prompt_max_comments,
        max_chars=dispatch.worker_prompt_max_comment_chars,
        sanitize=defang_closing_keywords,
    )
