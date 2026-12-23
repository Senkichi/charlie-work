from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from charlie_work import github as github_module
from charlie_work.github import _job_id_from_link, _run_id_from_link
from charlie_work.issue_linking import linked_issue_number
from _fakes_github_ops import NamedOpsFake


class FakeGitHub(NamedOpsFake):
    _named_ops_base_run = True

    def __init__(self, repo_root: Any = None, dry_run: bool = False) -> None:
        self.repo_root = repo_root
        self.dry_run = dry_run
        self.issues = [
            {
                "number": 123,
                "title": "Fix search",
                "url": "https://example.test/issues/123",
                "body": "Search is broken",
                "labels": [{"name": "automated-ready"}],
                "state": "OPEN",
            }
        ]
        self.prs = [
            {
                "number": 456,
                "title": "Fix #123: search",
                "url": "https://example.test/pull/456",
                "headRefName": "agent/issue-123-fix-search",
                "baseRefName": "main",
                "headRefOid": "sha-abc123",
                "mergeStateStatus": "CLEAN",
                "body": "Closes #123\n\nTests: regression coverage added.",
                "labels": [],
                "isCrossRepository": False,
                "state": "OPEN",
            }
        ]
        self.labels_added: list[tuple[int, str]] = []
        self.labels_removed: list[tuple[int, str]] = []
        self.labels_created: list[tuple[str, str, str]] = []
        self.pr_labels_added: list[tuple[int, str]] = []
        self.add_pr_label_ok = True
        self.prs_created: list[dict[str, Any]] = []
        self.pr_create_return: int | None = None
        self.merged: list[tuple[int, str]] = []
        self.merged_admin_flags: list[bool] = []
        self.merged_merge_flags: list[tuple[str, ...]] = []
        self.deleted_branches: list[str] = []
        self.delete_branch_ok = True
        self.update_branch_ok = True
        self.pr_update_branch_calls: list[int] = []
        self.pr_ready_calls: list[int] = []
        self.pr_ready_ok = True
        self.pr_ready_error: str | None = None
        self.pr_close_calls: list[int] = []
        self.pr_close_ok = True
        self.pr_close_error: str | None = None
        self.pr_reopen_calls: list[int] = []
        self.pr_reopen_ok = True
        self.pr_reopen_error: str | None = None
        self.push_empty_commit_calls: list[str] = []
        self.push_empty_commit_ok = True
        self.push_empty_commit_error: str | None = None
        self.pr_head_shas: dict[int, str] = {}
        self.diffs: dict[int, str] = {}
        self.pr_commits_by_number: dict[int, list[dict[str, Any]] | None] = {}
        self.pr_external_issue_comments: dict[int, list[dict[str, Any]]] = {}
        self.pr_external_reviews: dict[int, list[dict[str, Any]]] = {}
        self.pr_external_review_comments: dict[int, list[dict[str, Any]]] = {}
        self.pr_edits: list[tuple[int, str]] = []
        self.issue_body_edits: list[tuple[int, str]] = []
        self.comment_edits: list[tuple[str, str]] = []
        self.pr_comments_posted: list[tuple[int, str]] = []
        self.job_logs: dict[int, str] = {}
        self.closed_issues: list[int] = []
        self.commits: dict[str, dict[str, Any]] = {}
        self.base_head_sha = "base-sha"
        self.compare_overrides: dict[tuple[str, str], dict[str, Any] | None] = {}
        self.compare_diff_overrides: dict[tuple[str, str], str | None] = {}
        self.branch_protection_overrides: dict[str, dict[str, Any] | None] = {}
        self.branch_protection_calls: list[str] = []
        self._record_pr_heads(self.prs)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name == "base_head_sha" and hasattr(self, "commits"):
            if value not in self.commits:
                self.commits[value] = {"parents": []}
        elif name == "prs" and hasattr(self, "commits") and hasattr(self, "base_head_sha"):
            self._record_pr_heads(value)

    def _record_pr_heads(self, prs: list[dict[str, Any]]) -> None:
        base = self.base_head_sha
        for pr in prs:
            head = pr.get("headRefOid")
            if head and head not in self.commits:
                self.commits[head] = {"parents": [{"sha": base}]}

    def check_graphql_rate_limit(self, threshold: int) -> tuple[bool, int, int | None]:
        return (True, 10000, 0)

    def invalidate_list_cache(self) -> None:
        self.list_cache_invalidations = getattr(self, "list_cache_invalidations", 0) + 1

    def issue_list(self, labels=None, state=None):
        if isinstance(labels, str):
            ready_label = labels
            issues = [
                issue
                for issue in self.issues
                if ready_label in [label["name"] for label in issue.get("labels", [])]
            ]
        elif labels:
            issues = [
                issue
                for issue in self.issues
                if any(
                    label in [label_obj["name"] for label_obj in issue.get("labels", [])]
                    for label in labels
                )
            ]
        else:
            issues = self.issues
        if state is not None:
            wanted = state.upper()
            if wanted == "ALL":
                return issues
            issues = [
                issue for issue in issues if (issue.get("state") or "OPEN").upper() == wanted
            ]
        return issues

    def issue_view(self, number: int):
        for issue in self.issues:
            if issue["number"] == number:
                return issue
        raise ValueError(f"Issue {number} not found")

    def issue_timeline_events(self, number: int) -> list[dict[str, Any]] | None:
        return self.ops.resolve("issue_timeline_events", (number,), {}, default=lambda: [])

    def pr_list(self):
        return [pr for pr in self.prs if pr.get("state", "OPEN").upper() == "OPEN"]

    def pr_list_with_checks(self):
        return self.pr_list()

    def merged_pr_list(self):
        return [pr for pr in self.prs if pr.get("state", "OPEN").upper() == "MERGED"]

    def merged_prs_for_issue(self, issue_number: int, branch_prefix: str):
        matched = []
        for pr in self.prs:
            if pr.get("state", "OPEN").upper() != "MERGED":
                continue
            bound = linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=branch_prefix,
            )
            if bound == issue_number:
                matched.append(pr)
        return github_module._MergedPRSearchResult(matched, ok=True)

    def pr_view(self, number: int, *, fields: str | None = None):
        for pr in self.prs:
            if pr["number"] == number:
                pr_copy = dict(pr)
                if number in self.pr_head_shas:
                    pr_copy["headRefOid"] = self.pr_head_shas[number]
                return pr_copy
        raise ValueError(f"PR {number} not found")

    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None:
        self.prs_created.append({"head": head, "base": base, "title": title, "body": body})
        return self.pr_create_return

    def pr_commits(self, number: int) -> list[dict[str, Any]] | None:
        if number in self.pr_commits_by_number:
            return self.pr_commits_by_number[number]
        return []

    def pr_checks(self, number: int):
        return [
            {"name": "Tests passed", "state": "SUCCESS"},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]

    def check_run_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        return []

    def pr_diff(self, number: int):
        if number in self.diffs:
            return self.diffs[number]
        return "diff --git a/file b/file"

    def add_issue_label(self, number: int, label: str) -> bool:
        self.labels_added.append((number, label))
        return True

    def remove_issue_label(self, number: int, label: str) -> bool:
        self.labels_removed.append((number, label))
        return True

    def add_pr_label(self, number: int, label: str) -> bool:
        self.pr_labels_added.append((number, label))
        return self.add_pr_label_ok

    def close_issue(self, number: int) -> bool:
        self.closed_issues.append(number)
        for issue in self.issues:
            if issue["number"] == number:
                issue["state"] = "CLOSED"
                break
        return True

    def issue_comment(self, number: int, body_file: Path) -> None:
        posted = getattr(self, "issue_comments_posted", [])
        posted.append((number, Path(body_file).read_text(encoding="utf-8")))
        self.issue_comments_posted = posted

    def name_with_owner(self) -> str:
        return "test-owner/test-repo"

    def merge_pr(
        self, number: int, strategy: str, admin: bool = False, merge_flags: tuple[str, ...] = ()
    ) -> str:
        self.merged.append((number, strategy))
        if merge_flags:
            self.merged_admin_flags.append("--admin" in merge_flags)
        else:
            self.merged_admin_flags.append(admin)
        self.merged_merge_flags.append(merge_flags)

        pr: dict[str, Any] | None = None
        for candidate in self.prs:
            if candidate.get("number") == number:
                pr = candidate
                break
        if pr is not None:
            base_ref = pr.get("baseRefName") or "main"
            head_sha = pr.get("headRefOid")
            old_base = self.base_head_sha
            merge_sha = f"{base_ref}-merged-{head_sha}"
            self.commits[merge_sha] = {
                "parents": [{"sha": old_base}, {"sha": head_sha}],
                "committer": {"login": "web-flow"},
                "commit": {"committer": {"name": "GitHub"}},
            }
            self.base_head_sha = merge_sha

        return "merged"

    def delete_branch(self, branch: str) -> bool:
        self.deleted_branches.append(branch)
        return self.delete_branch_ok

    def pr_ready(self, number: int) -> github_module.GitHubRunResult:
        self.pr_ready_calls.append(number)
        if self.pr_ready_ok:
            for pr in self.prs:
                if pr["number"] == number:
                    pr["isDraft"] = False
                    break
            return github_module.GitHubRunResult(
                ok=True, returncode=0, stdout="", stderr="", value=None, error=None
            )
        error = self.pr_ready_error or "gh: pull request #%d is not ready for review" % number
        return github_module.GitHubRunResult(
            ok=False, returncode=1, stdout="", stderr=error, value=None, error=error
        )

    def pr_close(self, number: int) -> github_module.GitHubRunResult:
        self.pr_close_calls.append(number)
        if self.pr_close_ok:
            for pr in self.prs:
                if pr["number"] == number:
                    pr["state"] = "CLOSED"
                    break
            return github_module.GitHubRunResult(
                ok=True, returncode=0, stdout="", stderr="", value=None, error=None
            )
        error = self.pr_close_error or "gh: could not close pull request #%d" % number
        return github_module.GitHubRunResult(
            ok=False, returncode=1, stdout="", stderr=error, value=None, error=error
        )

    def pr_reopen(self, number: int) -> github_module.GitHubRunResult:
        self.pr_reopen_calls.append(number)
        if self.pr_reopen_ok:
            for pr in self.prs:
                if pr["number"] == number:
                    pr["state"] = "OPEN"
                    break
            return github_module.GitHubRunResult(
                ok=True, returncode=0, stdout="", stderr="", value=None, error=None
            )
        error = self.pr_reopen_error or "gh: could not reopen pull request #%d" % number
        return github_module.GitHubRunResult(
            ok=False, returncode=1, stdout="", stderr=error, value=None, error=error
        )

    def push_empty_commit(self, branch: str) -> github_module.GitHubRunResult:
        self.push_empty_commit_calls.append(branch)
        if self.push_empty_commit_ok:
            for pr in self.prs:
                if pr.get("headRefName") == branch:
                    old_head = pr.get("headRefOid", "")
                    pr["headRefOid"] = f"{old_head}-empty-commit"
                    break
            return github_module.GitHubRunResult(
                ok=True, returncode=0, stdout="", stderr="", value=None, error=None
            )
        error = self.push_empty_commit_error or f"gh: could not push empty commit to {branch!r}"
        return github_module.GitHubRunResult(
            ok=False, returncode=1, stdout="", stderr=error, value=None, error=error
        )

    def pr_update_branch(self, pr_number: int) -> bool:
        self.pr_update_branch_calls.append(pr_number)
        for pr in self.prs:
            if pr["number"] == pr_number:
                old_head = pr.get("headRefOid", "")
                new_head = f"{old_head}-updated"
                pr["headRefOid"] = new_head
                pr["mergeStateStatus"] = "CLEAN"
                base_ref = pr.get("baseRefName") or "main"
                base_head = self.base_head_sha
                self.compare_overrides[(base_ref, new_head)] = {
                    "base_commit": {"sha": base_head},
                    "merge_base_commit": {"sha": base_head},
                }
                self.commits[new_head] = {
                    "parents": [
                        {"sha": old_head},
                        {"sha": base_head},
                    ],
                    "committer": {"login": "web-flow"},
                    "commit": {"committer": {"name": "GitHub"}},
                }
                return self.update_branch_ok
        return False

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
        open_issues: set[int] = set()
        for number in issue_numbers:
            for issue in self.issues:
                if issue["number"] == number and str(issue.get("state") or "").upper() == "OPEN":
                    open_issues.add(number)
                    break
        return open_issues

    def issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]:
        return {n: github_module.get_github_issue_dependencies(self, n) for n in issue_numbers}

    def run(self, args: list[str], *, json_output: bool = False, allow_failure: bool = False):
        if "dependencies" in " ".join(args):
            if hasattr(self, "dependencies_response"):
                return self.dependencies_response
            return [] if json_output else ""
        joined = " ".join(args)
        m = re.search(r"/issues/(\d+)/comments", joined)
        if m and "/pulls/" not in joined:
            return self.pr_external_issue_comments.get(int(m.group(1)), [])
        m = re.search(r"/pulls/(\d+)/reviews", joined)
        if m and "/comments" not in joined:
            return self.pr_external_reviews.get(int(m.group(1)), [])
        m = re.search(r"/pulls/(\d+)/comments", joined)
        if m and "/reviews/" not in joined:
            return self.pr_external_review_comments.get(int(m.group(1)), [])
        if args[0] == "api" and "pulls?state=all" in args[1]:
            url = args[1]
            page_match = re.search(r"[?&]page=(\d+)", url)
            page = int(page_match.group(1)) if page_match else 1
            per_page_match = re.search(r"[?&]per_page=(\d+)", url)
            per_page = int(per_page_match.group(1)) if per_page_match else 100
            start = (page - 1) * per_page
            return self.prs[start : start + per_page]
        if args[0] == "api" and "issues?state=all" in args[1]:
            url = args[1]
            page_match = re.search(r"[?&]page=(\d+)", url)
            page = int(page_match.group(1)) if page_match else 1
            per_page_match = re.search(r"[?&]per_page=(\d+)", url)
            per_page = int(per_page_match.group(1)) if per_page_match else 100
            start = (page - 1) * per_page
            return self.issues[start : start + per_page]
        if json_output:
            return []
        return ""

    def commit(self, sha: str) -> github_module.GitHubRunResult:
        commit = self.commits.get(sha)
        if not isinstance(commit, dict):
            return github_module.GitHubRunResult(
                ok=False,
                returncode=1,
                stdout="",
                stderr="",
                value=None,
                error=f"commit {sha} not found",
            )
        return github_module.GitHubRunResult(
            ok=True, returncode=0, stdout="", stderr="", value=commit
        )

    def _ancestors(self, sha: str) -> set[str]:
        seen: set[str] = set()
        stack = [sha]
        while stack:
            current = stack.pop()
            if current in seen or not current:
                continue
            seen.add(current)
            commit = self.commits.get(current)
            if not isinstance(commit, dict):
                continue
            for parent in commit.get("parents", []):
                if isinstance(parent, dict):
                    parent_sha = parent.get("sha")
                else:
                    parent_sha = parent
                if parent_sha:
                    stack.append(parent_sha)
        return seen

    def _merge_base(self, base_sha: str, head_sha: str) -> str | None:
        base_ancestors = self._ancestors(base_sha)
        head_ancestors = self._ancestors(head_sha)
        common = base_ancestors & head_ancestors
        if not common:
            return None
        best = [
            sha
            for sha in common
            if not any(sha in self._ancestors(other) and sha != other for other in common)
        ]
        if not best:
            best = list(common)

        def _distance(source: str, target: str) -> int:
            if source == target:
                return 0
            visited: set[str] = {source}
            queue: list[tuple[str, int]] = [(source, 0)]
            while queue:
                current, dist = queue.pop(0)
                commit = self.commits.get(current)
                if not isinstance(commit, dict):
                    continue
                for parent in commit.get("parents", []):
                    if isinstance(parent, dict):
                        parent_sha = parent.get("sha")
                    else:
                        parent_sha = parent
                    if parent_sha == target:
                        return dist + 1
                    if parent_sha and parent_sha not in visited:
                        visited.add(parent_sha)
                        queue.append((parent_sha, dist + 1))
            return len(self.commits)

        best.sort(key=lambda sha: (_distance(base_sha, sha), _distance(head_sha, sha), sha))
        return best[0]

    def compare(self, base: str, head: str) -> dict[str, Any] | None:
        override = self.compare_overrides.get((base, head))
        if override is not None:
            return override
        base_head = self.base_head_sha

        matching_pr = None
        for pr in self.prs:
            if pr.get("headRefOid") == head:
                matching_pr = pr
                break
        if matching_pr is None:
            for pr_number, pr_head in self.pr_head_shas.items():
                if pr_head == head:
                    for pr in self.prs:
                        if pr.get("number") == pr_number:
                            matching_pr = pr
                            break
                    break

        if base_head in self.commits and head in self.commits:
            merge_base = self._merge_base(base_head, head)
            base_current = merge_base == base_head
            if base_current and str(matching_pr.get("mergeStateStatus") or "").upper() == "BEHIND":
                return {
                    "base_commit": {"sha": base_head},
                    "merge_base_commit": {"sha": f"{base_head}-stale"},
                }
            return {
                "base_commit": {"sha": base_head},
                "merge_base_commit": {"sha": merge_base if merge_base else ""},
            }

        if (
            matching_pr is not None
            and str(matching_pr.get("mergeStateStatus") or "").upper() == "BEHIND"
        ):
            return {
                "base_commit": {"sha": base_head},
                "merge_base_commit": {"sha": f"{base_head}-stale"},
            }
        return {
            "base_commit": {"sha": base_head},
            "merge_base_commit": {"sha": base_head},
        }

    def compare_diff(self, base: str, head: str) -> str | None:
        override = self.compare_diff_overrides.get((base, head), "_unset")
        if override != "_unset":
            return override
        return f"diff --git a/interdiff b/interdiff\n--- a/interdiff\n+++ b/interdiff\n@@ -1 +1 @@\n-{base}\n+{head}\n"

    def branch_protection(self, base: str) -> dict[str, Any] | None:
        self.branch_protection_calls.append(base)
        return self.branch_protection_overrides.get(base)

    def label_create(self, label: str, color: str, description: str) -> None:
        self.labels_created.append((label, color, description))

    def label_list(self) -> list[dict[str, object]]:
        return [{"name": name} for name, _color, _desc in self.labels_created]

    def pr_comment(self, number: int, body_file: Path) -> None:
        self.pr_comments_posted.append((number, body_file.read_text(encoding="utf-8")))

    def pr_edit(self, number: int, body_file: Path) -> None:
        body = body_file.read_text(encoding="utf-8")
        self.pr_edits.append((number, body))
        for pr in self.prs:
            if pr["number"] == number:
                pr["body"] = body
                break

    def edit_issue_body(self, number: int, body: str) -> bool:
        self.issue_body_edits.append((number, body))
        for issue in self.issues:
            if issue["number"] == number:
                issue["body"] = body
                break
        return True

    def edit_issue_comment(self, comment_id: str, body: str) -> bool:
        self.comment_edits.append((comment_id, body))
        return True

    def remove_pr_label(self, number: int, label: str) -> bool:
        return True

    def actions_job(self, job_id: int) -> dict[str, Any] | None:
        return None

    def commit_check_runs(self, sha: str) -> list[dict[str, Any]] | None:
        return None

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        return None

    def validate_field_lists(self) -> None:
        pass


class FakeGitHubWithChecks(FakeGitHub):
    def __init__(self, checks: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.checks = checks if checks is not None else []

    def pr_checks(self, number: int) -> list[dict[str, Any]]:
        return [
            {
                **check,
                "databaseId": check.get("databaseId", _job_id_from_link(check.get("link"))),
                "runId": check.get("runId", _run_id_from_link(check.get("link"))),
            }
            for check in self.checks
        ]


class FakeGitHubWithChecksAndAnnotations(FakeGitHubWithChecks):
    def __init__(
        self,
        checks: list[dict[str, Any]] | None = None,
        annotations_by_check_run_id: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        super().__init__(checks=checks)
        self.annotations_by_check_run_id = annotations_by_check_run_id or {}

    def check_run_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        return self.annotations_by_check_run_id.get(check_run_id, [])


class FakeGitHubWithMissingRequired(FakeGitHubWithChecks):
    def __init__(self) -> None:
        super().__init__(checks=[])


class FakeGitHubWithMissingRequiredAndRuns(FakeGitHubWithMissingRequired):
    def __init__(self, runs: list[dict[str, Any]] | None) -> None:
        super().__init__()
        self._runs = runs

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        return self._runs


class _IssueViewCountingGitHub(FakeGitHub):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.issue_view_calls: list[int] = []

    def issue_view(self, number: int):
        self.issue_view_calls.append(number)
        return super().issue_view(number)
