"""Shared fixtures for ``test_reconcile.py``'s externally-imported surface.

Hoisted out of ``test_reconcile.py`` (issue #1284): its own minimal
reconcile-pass ``FakeGitHub`` double, PR/issue payload builders, and a
completed-worktree git fixture builder, all imported by other test
modules. This module used to carry its own bare-remote-plus-clone
builder, a stale copy that missed the per-process git template; its
importers now take ``_worktree_fixtures._init_bare_remote_and_clone``
directly (issue #2303).

Issue #1559 (Track-1 split of ``test_reconcile.py``) added the shared
check-run / review-decision / empty-stdout helpers the new sibling modules
need -- symbols consumed by more than one sibling live here because test
modules may not import from each other.

This ``FakeGitHub`` is unrelated to ``tests/_fakes_github.py``'s
``FakeGitHub`` (the orchestrator-suite-wide fake hoisted out of
``test_charlie_work.py``) -- it is a narrower, reconcile-pass-only double
that happens to share the name. The two must never be merged, aliased to
the same bare name in one module, or made to subclass one another.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from _worktree_fixtures import _git
from charlie_work import github as github_module
from charlie_work.config import OrchestratorConfig
from charlie_work.github_capabilities.listings import (
    _normalize_reconcile_issue,
    _normalize_reconcile_pr,
    read_listing_pages,
)
from charlie_work.issue_linking import linked_issue_number
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import (
    AVIATOR_BLOCKED_MESSAGE,
    AVIATOR_CHECK_NAME,
    _LIST_LIMIT as reconcile_list_limit,
)
from charlie_work.worktree import create_worktree


class FakeGitHub:
    """Records every call so tests can assert detect_drift never mutates."""

    def __init__(
        self,
        *,
        prs: list[dict[str, Any]],
        issues: list[dict[str, Any]],
        fail_add_labels: set[tuple[int, str]] | None = None,
        fail_remove_labels: set[tuple[int, str]] | None = None,
        repo_root: Any = None,
        pr_create_return: int | None = None,
        rate_limit_sufficient: bool = True,
        rate_limit_remaining: int = 10000,
        rate_limit_reset: int = 0,
    ) -> None:
        self._prs = prs
        self._issues = issues
        self.run_calls: list[list[str]] = []
        self.listing_calls: list[tuple[Any, ...]] = []
        self.labels_added: list[tuple[int, str]] = []
        self.labels_removed: list[tuple[int, str]] = []
        self.closed_issues: list[int] = []
        self._fail_add_labels = fail_add_labels or set()
        self._fail_remove_labels = fail_remove_labels or set()
        self.repo_root = repo_root
        self.prs_created: list[dict[str, Any]] = []
        self.pr_create_return = pr_create_return
        self._rate_limit_sufficient = rate_limit_sufficient
        self._rate_limit_remaining = rate_limit_remaining
        self._rate_limit_reset = rate_limit_reset
        # PR-scoped label tracking, distinct from the issue-scoped lists above.
        self.pr_labels_added: list[tuple[int, str]] = []
        self.pr_labels_removed: list[tuple[int, str]] = []
        self._fail_add_pr_labels: set[tuple[int, str]] = set()
        self._fail_remove_pr_labels: set[tuple[int, str]] = set()
        # sha -> list of check-run dicts, for detect_aviator_stale_blocked.
        self.check_runs_by_sha: dict[str, list[dict[str, Any]]] = {}
        self.commit_check_runs_calls: list[str] = []

    def run(self, args: list[str], *, json_output: bool = False, allow_failure: bool = False):
        self.run_calls.append(args)
        if args[:2] == ["pr", "list"]:
            return self._prs
        if args[:2] == ["issue", "list"]:
            # Model the real ``gh issue list --state all --limit 500`` cap for
            # mutation tests that revert _fetch_issues to the pre-#762 path.
            return self._issues[:reconcile_list_limit]
        if args[0] == "api" and "pulls?state=all" in args[1]:
            url = args[1]
            page_match = re.search(r"[?&]page=(\d+)", url)
            page = int(page_match.group(1)) if page_match else 1
            per_page_match = re.search(r"[?&]per_page=(\d+)", url)
            per_page = int(per_page_match.group(1)) if per_page_match else 100
            start = (page - 1) * per_page
            return self._prs[start : start + per_page]
        if args[0] == "api" and "issues?state=all" in args[1]:
            url = args[1]
            page_match = re.search(r"[?&]page=(\d+)", url)
            page = int(page_match.group(1)) if page_match else 1
            per_page_match = re.search(r"[?&]per_page=(\d+)", url)
            per_page = int(per_page_match.group(1)) if per_page_match else 100
            start = (page - 1) * per_page
            return self._issues[start : start + per_page]
        if args[0] == "api":
            return [] if json_output else ""
        raise AssertionError(f"unexpected gh.run call: {args}")

    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        self.listing_calls.append(("all_pull_requests", state))
        source = self._prs
        if state == "open":
            source = [pr for pr in source if str(pr.get("state") or "OPEN").upper() == "OPEN"]

        def fetch_page(page: int) -> list[dict[str, Any]]:
            self.run_calls.append(
                [
                    "api",
                    f"repos/{{owner}}/{{repo}}/pulls?state={state}&per_page=100&page={page}",
                ]
            )
            start = (page - 1) * 100
            return source[start : start + 100]

        rows = read_listing_pages(
            fetch_page,
            per_page=100,
            max_pages=max_pages,
            route=f"gh api pulls?state={state}",
        )
        return [_normalize_reconcile_pr(row) for row in rows]

    def all_issues(self) -> list[dict[str, Any]]:
        self.listing_calls.append(("all_issues",))

        def fetch_page(page: int) -> list[dict[str, Any]]:
            self.run_calls.append(
                [
                    "api",
                    f"repos/{{owner}}/{{repo}}/issues?state=all&per_page=100&page={page}",
                ]
            )
            start = (page - 1) * 100
            return self._issues[start : start + 100]

        rows = read_listing_pages(
            fetch_page,
            per_page=100,
            max_pages=None,
            route="gh api issues?state=all",
        )
        return [
            _normalize_reconcile_issue(issue)
            for issue in rows
            if isinstance(issue, dict) and not issue.get("pull_request")
        ]

    def pr_list(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [pr for pr in self._prs if str(pr.get("state") or "OPEN").upper() == "OPEN"]

    def add_issue_label(self, number: int, label: str) -> bool:
        self.labels_added.append((number, label))
        return (number, label) not in self._fail_add_labels

    def remove_issue_label(self, number: int, label: str) -> bool:
        self.labels_removed.append((number, label))
        return (number, label) not in self._fail_remove_labels

    def close_issue(self, number: int) -> bool:
        """Record the closure and flip the served issue's state, the same
        way the real API's next ``issue list`` would report it -- so a
        re-detect in the same reconcile pass sees the issue as CLOSED."""
        self.closed_issues.append(number)
        for issue in self._issues:
            if issue["number"] == number:
                issue["state"] = "CLOSED"
        return True

    def add_pr_label(self, number: int, label: str) -> bool:
        self.pr_labels_added.append((number, label))
        return (number, label) not in self._fail_add_pr_labels

    def remove_pr_label(self, number: int, label: str) -> bool:
        self.pr_labels_removed.append((number, label))
        return (number, label) not in self._fail_remove_pr_labels

    def commit_check_runs(self, sha: str) -> list[dict[str, Any]] | None:
        self.commit_check_runs_calls.append(sha)
        return self.check_runs_by_sha.get(sha)

    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None:
        self.prs_created.append({"head": head, "base": base, "title": title, "body": body})
        return self.pr_create_return

    def check_graphql_rate_limit(self, threshold: int) -> tuple[bool, int, int | None]:
        return (
            self._rate_limit_sufficient,
            self._rate_limit_remaining,
            self._rate_limit_reset,
        )

    def name_with_owner(self) -> str:
        return "owner/test-repo"

    def issue_view(self, number: int):
        # Issue #1241: the salvage lane's pre-open supersession check calls
        # ``gh.issue_view`` to re-check live issue state. Return the configured
        # issue so the closed-issue check can fire in tests that plant a CLOSED
        # issue; raise like the real client when no issue matches.
        for issue in self._issues:
            if issue["number"] == number:
                return issue
        raise ValueError(f"Issue {number} not found")

    def merged_prs_for_issue(self, issue_number: int, branch_prefix: str):
        # Issue #1241: mirror ``_fakes_github.FakeGitHub.merged_prs_for_issue``
        # so the salvage supersession check's merged-PR probe works against this
        # narrower double too. Returns the typed ``MergedPRSearchResult`` so
        # ``.ok`` reads agree with production.
        matched = []
        for pr in self._prs:
            if pr.get("state", "OPEN").upper() != "MERGED":
                continue
            bound = linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=branch_prefix,
            )
            if bound == issue_number:
                matched.append(pr)
        return github_module.MergedPRSearchResult(matched, ok=True)

    def pr_view(self, number: int, *, fields: str = ""):
        for pr in self._prs:
            if pr["number"] == number:
                return dict(pr)
        raise ValueError(f"PR {number} not found")


def _pr(
    number: int,
    state: str = "OPEN",
    *,
    head_ref: str | None = None,
    body: str = "",
    title: str = "",
    is_cross_repository: bool = False,
    closed_at: str | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "url": f"https://example.test/pull/{number}",
        "headRefName": head_ref or f"agent/issue-{number}-x",
        "baseRefName": "main",
        "body": body,
        "state": state,
        "labels": [],
        "isCrossRepository": is_cross_repository,
        # Issue #1398: closedAt is part of RECONCILE_PR_FIELDS so the
        # closed-unmerged convergence rules can compare the PR's close time
        # against the issue's active-session start. None for OPEN PRs.
        "closedAt": closed_at,
    }


def _issue(number: int, labels: list[str], state: str = "OPEN") -> dict[str, Any]:
    return {
        "number": number,
        "title": f"issue {number}",
        "url": f"https://example.test/issues/{number}",
        "body": "",
        "labels": [{"name": label} for label in labels],
        "state": state,
    }


def _setup_completed_worktree(
    repo_root: Path, issue_number: int, dirty: bool = False
) -> tuple[Path, str]:
    """Create a worktree with one commit beyond origin/main. Return (worktree_path, branch)."""
    branch = f"agent/issue-{issue_number}"
    info = create_worktree(repo_root, branch, base_ref="origin/main")
    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")
    if dirty:
        (info.path / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    return info.path, branch


# ---------------------------------------------------------------------------
# detect_aviator_stale_blocked (job-cannon #1387/#1400/#1398/#1392, 2026-07-27)
# ---------------------------------------------------------------------------

_AVIATOR_FAILURE_OUTPUT = {
    "title": "Aviator checks - blocked",
    "summary": (
        "This PR is not ready to merge (currently in state blocked): "
        f"{AVIATOR_BLOCKED_MESSAGE}.\n\n### Pending Status Checks\n\n* ✅ 5 tests passing!"
    ),
}


def _aviator_check_run(
    conclusion: str | None, output: dict[str, Any] | None = None, *, run_id: int = 1
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": AVIATOR_CHECK_NAME,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "output": output or {},
    }


def _passing_check_run(name: str, *, run_id: int) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "output": {},
    }


def _write_review_decision(
    tmp_path: Path, config: OrchestratorConfig, pr_number: int, decision: dict[str, Any]
) -> None:
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(json.dumps(decision), encoding="utf-8")


class _EmptyStdoutGitHub:
    """``gh`` exits 0 but writes nothing to stdout.

    ``GitHub.run`` turns that into ``None`` (``if not output: return None`` on
    the success path) -- the exact value both reconcile fetchers used to
    coerce into ``[]``.
    """

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
    ) -> Any:
        return None

    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        return read_listing_pages(
            lambda _page: None,
            per_page=100,
            max_pages=max_pages,
            route=f"gh api pulls?state={state}",
        )

    def all_issues(self) -> list[dict[str, Any]]:
        return read_listing_pages(
            lambda _page: None,
            per_page=100,
            max_pages=None,
            route="gh api issues?state=all",
        )

    def check_graphql_rate_limit(self, threshold: int) -> tuple[bool, int, int]:
        return True, 10000, 0

    def invalidate_list_cache(self) -> None:
        return None


# ---------------------------------------------------------------------------
# LocalFileGitHub fixtures (issue #1969)
# ---------------------------------------------------------------------------


def _write_local_issue(
    issues_dir: Path,
    number: int,
    slug: str,
    title: str,
    state: str,
    labels: str,
    body: str,
) -> Path:
    """Write one local issue repository markdown file (``{number:03d}_{slug}.md``).

    Mirrors ``test_local_issues.py``'s private ``_write_issue`` so reconcile
    tests can serve issue snapshots from a real ``LocalFileGitHub`` instead
    of a fake -- the point of the #1969 regression coverage is exercising
    ``detect_drift``/``apply_fixes`` against the actual no-remote backend.
    ``labels`` is the raw YAML inline list (e.g. ``"[agent:done]"``).
    """
    path = issues_dir / f"{number:03d}_{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f'title: "{title}"\n'
        f"state: {state}\n"
        f"labels: {labels}\n"
        f"issue_number: {number}\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return path
