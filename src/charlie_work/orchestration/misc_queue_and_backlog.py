from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.backlog_reachability import (
    _get_open_blockers_for_issue,
    mention_scan_repo_context,
    scan_merged_pr_references,
)


def _merged_pr_referenced_issue_numbers(
    self,
    issues: list[dict[str, Any]],
    merged_prs: list[dict[str, Any]],
) -> tuple[
    set[int],
    set[int],
    set[int],
    dict[int, list[int]],
    dict[int, list[dict[str, Any]]],
]:
    current_repo: str | None = None
    other_repo_names: frozenset[str] = frozenset()
    if issues and merged_prs:
        current_repo, other_repo_names = mention_scan_repo_context(
            self.gh, self.repo_root, self.fleet_dir_override
        )
    return scan_merged_pr_references(
        issues,
        merged_prs,
        self.config.dispatch.branch_prefix,
        current_repo=current_repo,
        other_repo_names=other_repo_names,
    )


def _get_open_blockers(self, issue: dict[str, Any]) -> tuple[list[int], list[int]]:
    return _get_open_blockers_for_issue(self.gh, issue)


def _fetch_commit_retrying(self, sha: str, *, leg: str) -> tuple[dict[str, Any] | None, str]:
    return _wf._fetch_commit_retrying(self.gh, sha, leg=leg)


def _fetch_compare_retrying(
    self, base: str, head: str, *, leg: str
) -> tuple[dict[str, Any] | None, str]:
    return _wf._fetch_compare_retrying(self.gh, base, head, leg=leg)
