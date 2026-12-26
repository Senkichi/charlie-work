from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

from .config import DispatchConfig, OrchestratorConfig
from .github import GitHubError, GitHubLike, GitHubRunResult
from .github_capabilities.pull_requests import MergedPRSearchResult
from .local_no_remote import (
    NO_REMOTE as _NO_REMOTE,
    NoRemoteCiFleet,
    NoRemoteDiagnostics,
    NoRemoteListings,
    NoRemoteLookups,
    NoRemoteTimeline,
    NoRemoteWorkflowRuns,
    no_remote_result,
)
from .outbound_body_guard import (
    OutboundBodyGuardError,
    check_outbound_write,
    refusal_summary,
)
from .local_issue_files import (
    IssueFileError,
    IssueFileProblem,
    IssueScan,
    LocalIssue,
    append_comment,
    issue_number_from_name,
    new_issue_filename,
    render_flow_list,
    render_issue_text,
    rewrite_body,
    rewrite_frontmatter_key,
    scan_issues,
    write_text_atomic,
)
from .local_issue_commits import queue_issue_write
from .local_lane import (
    branch_head_sha,
    is_ancestor,
    is_patch_equivalent,
    worker_branch_heads,
)
from .safe_path import require_contained

logger = logging.getLogger(__name__)

_TRACKER_VERB_BY_KEY = {"state": "close", "labels": "label", "resolved": "close"}

_PARK_COMMENT_BRANCH_RE = re.compile(r"committed on branch `([^`]+)`")


def _closed_issue_work_unlanded(
    repo_root: Path, branch_prefix: str, issue: LocalIssue
) -> tuple[bool, list[str]]:
    if not (repo_root / ".git").exists():
        return False, []
    heads = worker_branch_heads(repo_root, branch_prefix, issue.number)
    for comment in issue.comments:
        for match in _PARK_COMMENT_BRANCH_RE.finditer(comment):
            name = match.group(1).strip().removeprefix("refs/heads/")
            if name and name not in heads:
                tip = branch_head_sha(repo_root, name)
                if tip is not None:
                    heads[name] = tip
    unlanded = False
    patch_equivalent: list[str] = []
    for name, tip in heads.items():
        if is_ancestor(repo_root, tip, "HEAD"):
            continue
        if is_patch_equivalent(repo_root, tip):
            patch_equivalent.append(name)
        else:
            unlanded = True
    return unlanded, patch_equivalent


_UNLIMITED_REMAINING = 5000


@dataclass(frozen=True)
class LocalFileGitHub(
    NoRemoteCiFleet,
    NoRemoteDiagnostics,
    NoRemoteListings,
    NoRemoteLookups,
    NoRemoteTimeline,
    NoRemoteWorkflowRuns,
):
    publishes_pull_requests: ClassVar[bool] = False

    repo_root: Path
    issues_dir: Path
    dry_run: bool = False
    state_dir: str | None = None
    branch_prefix: str = DispatchConfig.branch_prefix
    _list_cache: dict[Any, Any] = field(default_factory=dict, compare=False, repr=False)
    _reported: set[tuple[Path, str]] = field(default_factory=set, compare=False, repr=False)
    _unmerged_blocker_warned: set[int] = field(default_factory=set, compare=False, repr=False)
    _patch_equiv_satisfied: dict[int, tuple[tuple[str, ...], str]] = field(
        default_factory=dict, compare=False, repr=False
    )
    _patch_equiv_noted: set[int] = field(default_factory=set, compare=False, repr=False)

    def __post_init__(self) -> None:
        require_contained(self.repo_root, self.issues_dir, context="local_issues.issues_dir")

    def _scan(self) -> IssueScan:
        scan = scan_issues(self.issues_dir)
        self._handle_scan_problems(scan.problems)
        for issue in scan.issues:
            self._list_cache.setdefault(("issue_dependencies", issue.number), [])
        return scan

    def _handle_scan_problems(self, problems: tuple[IssueFileProblem, ...]) -> None:
        for problem in problems:
            if problem.path == self.issues_dir:
                raise GitHubError(f"local_issues.issues_dir: {problem.path}: {problem.reason}")
            key = (problem.path, problem.reason)
            if key in self._reported:
                continue
            self._reported.add(key)
            logger.warning("local issue file skipped: %s: %s", problem.path.name, problem.reason)

    def _issue_url(self, issue: LocalIssue) -> str:
        return f"local://{issue.path.relative_to(self.repo_root).as_posix()}"

    def _to_dict(self, issue: LocalIssue) -> dict[str, Any]:
        return issue.to_github_dict(url=self._issue_url(issue))

    def _mutate(self, number: int, key: str, update: Any) -> bool:
        issue = self._scan().by_number().get(number)
        if issue is None:
            logger.warning("local issue #%d not found under %s", number, self.issues_dir)
            return False
        rendered = update(issue)
        if rendered is None or self.dry_run:
            return True
        try:
            text = issue.path.read_bytes().decode("utf-8")
            write_text_atomic(issue.path, rewrite_frontmatter_key(text, key, rendered))
        except (OSError, UnicodeDecodeError, IssueFileError) as exc:
            logger.warning("local issue #%d: could not update '%s': %s", number, key, exc)
            return False
        queue_issue_write(
            self.repo_root, self.issues_dir, issue.path, _TRACKER_VERB_BY_KEY.get(key, "update")
        )
        return True

    def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]:
        wanted = {labels} if isinstance(labels, str) else set(labels or ())
        effective_state = str(state or "open").lower()
        selected = [
            issue
            for issue in self._scan().issues
            if wanted <= set(issue.labels)
            and (effective_state == "all" or issue.state.lower() == effective_state)
        ]
        return [self._to_dict(i) for i in sorted(selected, key=lambda i: i.number, reverse=True)]

    def issue_view(self, number: int, *, fields: str | None = None) -> dict[str, Any]:
        issue = self._scan().by_number().get(number)
        return self._to_dict(issue) if issue is not None else {}

    def close_issue(self, number: int) -> bool:
        closed = self._mutate(number, "state", lambda i: "closed" if i.is_open else None)
        if closed and not self.dry_run:
            today = datetime.now(UTC).date().isoformat()
            self._mutate(number, "resolved", lambda i: None if i.resolved else f'"{today}"')
        return closed

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
        by_number = self._scan().by_number()
        open_numbers = {n for n in issue_numbers if n in by_number and by_number[n].is_open}
        for n in issue_numbers:
            issue = by_number.get(n)
            if issue is None or issue.is_open:
                continue
            unlanded, patch_equivalent = _closed_issue_work_unlanded(
                self.repo_root, self.branch_prefix, issue
            )
            if unlanded:
                if n not in self._unmerged_blocker_warned:
                    self._unmerged_blocker_warned.add(n)
                    logger.warning(
                        "local issue #%d is closed but its worker branch is not "
                        "merged into HEAD; still counts as an open blocker",
                        n,
                    )
                open_numbers.add(n)
            elif patch_equivalent and n not in self._patch_equiv_noted:
                self._patch_equiv_noted.add(n)
                self._patch_equiv_satisfied[n] = (tuple(sorted(patch_equivalent)), "HEAD")
        return open_numbers

    def issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]:
        for number in issue_numbers:
            self._list_cache.setdefault(("issue_dependencies", number), [])
        return {number: [] for number in issue_numbers}

    def _next_issue_number(self) -> int:
        used = [
            number
            for entry in self.issues_dir.iterdir()
            if (number := issue_number_from_name(entry.name)) is not None
        ]
        return max(used, default=0) + 1

    def create_issue(self, title: str, body: str, labels: Sequence[str] = ()) -> int | None:
        self._scan()
        if self.dry_run:
            return None
        try:
            matches = check_outbound_write(
                surface="create_issue",
                parts=(("title", title), ("body", body)),
                repo_root=self.repo_root,
                state_dir=self.state_dir,
            )
        except OutboundBodyGuardError as exc:
            logger.warning("local issue create refused: %s", exc)
            return None
        if matches:
            logger.warning(
                "local issue create refused: %s", refusal_summary("create_issue", matches)
            )
            return None
        try:
            number = self._next_issue_number()
            path = self.issues_dir / new_issue_filename(number, title)
            created = datetime.now(UTC).date().isoformat()
            write_text_atomic(
                path,
                render_issue_text(title=title, body=body, labels=tuple(labels), created=created),
            )
        except (OSError, ValueError) as exc:
            logger.warning("local issue create failed: %s", exc)
            return None
        queue_issue_write(self.repo_root, self.issues_dir, path, "create")
        return number

    def edit_issue_body(self, number: int, body: str) -> bool:
        issue = self._scan().by_number().get(number)
        if issue is None:
            logger.warning("local issue #%d not found under %s", number, self.issues_dir)
            return False
        if self.dry_run:
            return False
        try:
            matches = check_outbound_write(
                surface="edit_issue_body",
                parts=(("body", body),),
                repo_root=self.repo_root,
                state_dir=self.state_dir,
                issue_number=number,
            )
        except OutboundBodyGuardError as exc:
            logger.warning("local issue #%d body edit refused: %s", number, exc)
            return False
        if matches:
            logger.warning(
                "local issue #%d body edit refused: %s",
                number,
                refusal_summary("edit_issue_body", matches),
            )
            return False
        try:
            text = issue.path.read_bytes().decode("utf-8")
            write_text_atomic(issue.path, rewrite_body(text, body))
        except (OSError, ValueError) as exc:
            logger.warning("local issue #%d: could not edit body: %s", number, exc)
            return False
        queue_issue_write(self.repo_root, self.issues_dir, issue.path, "update")
        return True

    def add_issue_label(self, number: int, label: str) -> bool:
        return self._mutate(
            number,
            "labels",
            lambda i: None if label in i.labels else render_flow_list((*i.labels, label)),
        )

    def remove_issue_label(self, number: int, label: str) -> bool:
        return self._mutate(
            number,
            "labels",
            lambda i: (
                render_flow_list(tuple(name for name in i.labels if name != label))
                if label in i.labels
                else None
            ),
        )

    def label_list(self) -> list[dict[str, Any]]:
        names = sorted({name for issue in self._scan().issues for name in issue.labels})
        return [{"name": name} for name in names]

    def label_create(self, label: str, color: str, description: str) -> None:
        return None

    def add_pr_label(self, number: int, label: str) -> bool:
        return False

    def remove_pr_label(self, number: int, label: str) -> bool:
        return False

    def issue_comment(self, number: int, body_file: Path) -> None:
        issue = self._scan().by_number().get(number)
        if issue is None:
            raise GitHubError(f"local issue #{number} not found under {self.issues_dir}")
        if self.dry_run:
            return
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            comment = body_file.read_text(encoding="utf-8")
            matches = check_outbound_write(
                surface="issue_comment",
                parts=(("body", comment),),
                repo_root=self.repo_root,
                state_dir=self.state_dir,
                issue_number=number,
            )
            if matches:
                raise GitHubError(refusal_summary("issue_comment", matches))
            text = issue.path.read_bytes().decode("utf-8")
            write_text_atomic(issue.path, append_comment(text, comment, timestamp=stamp))
        except OutboundBodyGuardError as exc:
            raise GitHubError(f"issue_comment #{number}: {exc}") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise GitHubError(f"local issue #{number}: could not append comment: {exc}") from exc
        queue_issue_write(self.repo_root, self.issues_dir, issue.path, "comment")

    def edit_issue_comment(self, comment_id: str, body: str) -> bool:
        return False

    def pr_discussion(
        self,
        pr_number: int,
        surface: Literal["issue_comments", "reviews", "review_comments"] = "issue_comments",
    ) -> list[dict[str, Any]] | None:
        return None

    def pr_comment(self, number: int, body_file: Path) -> None:
        raise GitHubError(_NO_REMOTE)

    def pr_edit(self, number: int, body_file: Path) -> None:
        raise GitHubError(_NO_REMOTE)

    def name_with_owner(self) -> str:
        return f"local/{self.repo_root.name}"

    def _repo_owner_name(self) -> tuple[str, str]:
        raise GitHubError(_NO_REMOTE)

    def compare(self, base: str, head: str) -> dict[str, Any] | None:
        return None

    def compare_diff(self, base: str, head: str) -> str | None:
        return None

    def commit(self, sha: str) -> GitHubRunResult:
        return no_remote_result()

    def invalidate_list_cache(self) -> None:
        return None

    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None:
        return None

    def pr_view(self, number: int, *, fields: str = "") -> dict[str, Any]:
        return {}

    def pr_list(self) -> list[dict[str, Any]]:
        return []

    def pr_list_with_checks(self) -> list[dict[str, Any]]:
        return []

    def pr_diff(self, number: int) -> str:
        return ""

    def pr_commits(self, number: int) -> list[dict[str, Any]] | None:
        return None

    def merged_pr_list(self) -> list[dict[str, Any]]:
        return []

    def merged_prs_for_issue(self, issue_number: int, branch_prefix: str) -> MergedPRSearchResult:
        return MergedPRSearchResult([], ok=True)

    def pr_ready(self, number: int) -> GitHubRunResult:
        return no_remote_result()

    def pr_close(self, number: int) -> GitHubRunResult:
        return no_remote_result()

    def pr_reopen(self, number: int) -> GitHubRunResult:
        return no_remote_result()

    def push_empty_commit(self, branch: str) -> GitHubRunResult:
        return no_remote_result()

    def merge_pr(
        self,
        number: int,
        strategy: str,
        admin: bool = False,
        merge_flags: tuple[str, ...] = (),
    ) -> str:
        raise GitHubError(_NO_REMOTE)

    def delete_branch(self, branch: str) -> bool:
        return False

    def pr_update_branch(self, pr_number: int) -> bool:
        return False

    def branch_protection(self, base: str) -> dict[str, Any] | None:
        return None

    def pr_checks(self, number: int) -> list[dict[str, Any]] | None:
        return None

    def check_run_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        return []

    def commit_check_runs(self, sha: str) -> list[dict[str, Any]] | None:
        return None

    def actions_job(self, job_id: int) -> dict[str, Any] | None:
        return None

    def check_run(self, check_run_id: int) -> dict[str, Any] | None:
        return None

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        return None

    def workflow_runs_for_check_suite(self, check_suite_id: int) -> list[dict[str, Any]] | None:
        return None

    def check_graphql_rate_limit(self, threshold: int = 0) -> tuple[bool, int, int | None]:
        return True, _UNLIMITED_REMAINING, None


def drain_patch_equiv_satisfied(
    github: GitHubLike,
) -> dict[int, tuple[tuple[str, ...], str]]:
    pending = getattr(github, "_patch_equiv_satisfied", None)
    if not pending:
        return {}
    drained = dict(pending)
    pending.clear()
    return drained


def github_client_for(
    repo_root: Path,
    config: OrchestratorConfig,
    *,
    github: Callable[..., GitHubLike],
    dry_run: bool = False,
) -> GitHubLike:
    local = config.local_issues
    if not local.enabled:
        return github(repo_root=repo_root, runtime=config.runtime, dry_run=dry_run)
    return LocalFileGitHub(
        repo_root=repo_root,
        issues_dir=repo_root / local.issues_dir,
        dry_run=dry_run,
        state_dir=config.runtime.state_dir,
        branch_prefix=config.dispatch.branch_prefix,
    )
