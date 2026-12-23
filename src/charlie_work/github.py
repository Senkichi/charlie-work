from __future__ import annotations

import logging
import random  # noqa: F401  (tests patch github.random.uniform)
import re
import subprocess  # noqa: F401  (tests patch github.subprocess.run)
import time  # noqa: F401  (tests patch github.time.sleep)
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .config import RuntimeConfig

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
from ci_fleet.github import GitHubClient, GitHubError  # noqa: F401  (deliberate re-export)

from .checks import _run_id_from_link  # noqa: F401  (deliberate re-export)
from .github_body_scan import (  # noqa: F401  (deliberate re-export)
    detect_prose_only_dependencies,
    issue_numbers_mentioned_by_pr,
    parse_blockers,
)
from .github_capabilities import (
    ChecksLike,
    CommentsLike,
    GitHubRunResult,
    build_circuit_breaker_state,
    ISSUE_LIST_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py et al.)
    ISSUE_VIEW_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py et al.)
    IssuesLike,
    LABEL_LIST_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py et al.)
    LabelsLike,
    MERGED_PR_LIST_FIELDS,  # noqa: F401  (deliberate re-export; test_github.py et al.)
    MergeBranchLike,
    MergedPRSearchResult,
    PR_CHECKS_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py et al.)
    PR_LIST_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py et al.)
    PR_VIEW_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py et al.)
    PullRequestsLike,
    RECONCILE_ISSUE_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py)
    RECONCILE_PR_FIELDS,  # noqa: F401  (deliberate re-export; doctor.py)
    RepoMetaLike,
    TimelineLike,
    WorkflowRunsLike,
    _ADMIN_FLAG,
    _STRATEGY_FLAGS,
)

from .workflow_run_plans import plan_superseded_cancels
from .github_capabilities import _LIST_LIMIT  # noqa: F401  (deliberate re-export)
from .github_capabilities import _job_id_from_link  # noqa: F401  (deliberate re-export)
from .github_capabilities import _pr_number_from_url  # noqa: F401  (deliberate re-export)
from .github_capabilities import (  # noqa: F401  (deliberate re-export)
    get_github_issue_dependencies,
)
from .github_delegation import _COLLABORATORS, _install_delegates
from .github_delegation import _ROUTES, _SIGNATURE_SOURCE, _make_delegate  # noqa: F401 (deliberate re-export)
from .github_capabilities._outcome import (  # noqa: F401  (deliberate re-export)
    CIRCUIT_OPEN_RETURNCODE as _CIRCUIT_OPEN_RETURNCODE,
    TIMEOUT_RETURNCODE as _TIMEOUT_RETURNCODE,
    GitHubNotFoundError,
    is_not_found_gh_error as _is_not_found_gh_error,
)
from .ci_fleet_client import CiFleetClient
from .github_capabilities.legacy_run import run_legacy
from .github_capabilities.transport_wiring import build_guarded_transport
from .github_transport.guarded import Adapters

from .issue_linking import _CLOSING_KEYWORDS_ALT
from .transient_errors import is_transient_network_error

logger = logging.getLogger(__name__)

_JITTER_FRACTION = 0.25

PR_VIEW_MERGED_FIELDS = "state,mergedAt,headRefOid"
WORKTREE_PR_HEAD_FIELDS = "number"
WORKTREE_ISSUE_STATE_FIELDS = "state"
MERGED_PR_REST_ONLY_FIELDS = ("mergeCommitOid",)
CLOSING_KEYWORD_PR_FIELDS = "title,body,headRefName,baseRefName,headRefOid,isCrossRepository"
PR_CLOSING_ISSUES_FIELDS = "closingIssuesReferences"
PROBE_NUMBER_FIELDS = "number"

_DELETE_BRANCH_FLAG = "--delete-branch"
ORCHESTRATOR_MANAGED_MERGE_FLAGS: frozenset[str] = frozenset(
    {*_STRATEGY_FLAGS.values(), _DELETE_BRANCH_FLAG, _ADMIN_FLAG}
)


class GraphQLBudgetError(GitHubError):
    def __init__(self, remaining: int, reset_at: int | None, threshold: int) -> None:
        self.remaining = remaining
        self.reset_at = reset_at
        self.threshold = threshold
        super().__init__(
            f"GraphQL rate limit remaining ({remaining}) is below configured "
            f"threshold ({threshold}); reset at {reset_at}"
        )


_MergedPRSearchResult = MergedPRSearchResult


@dataclass(frozen=True)
class GitHub:
    repo_root: Path
    dry_run: bool = False
    runtime: RuntimeConfig | None = None
    adapters: Adapters | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_list_cache", {})
        object.__setattr__(
            self, "_circuit_breaker_state", build_circuit_breaker_state(self.runtime)
        )
        object.__setattr__(self, "_pass_deadline_exceeded", None)
        object.__setattr__(self, "_transport_v2", build_guarded_transport(self))
        for collab_attr, collab_cls in _COLLABORATORS:
            object.__setattr__(self, collab_attr, collab_cls(self))

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
        long_call: bool = False,
    ) -> Any:
        return run_legacy(
            self,
            args,
            json_output=json_output,
            allow_failure=allow_failure,
            long_call=long_call,
        )

    def ci_fleet_client(self) -> GitHubClient:
        return CiFleetClient(self._transport_v2)


_install_delegates(GitHub)


@runtime_checkable
class GitHubLike(
    CommentsLike,
    LabelsLike,
    ChecksLike,
    RepoMetaLike,
    PullRequestsLike,
    IssuesLike,
    MergeBranchLike,
    TimelineLike,
    WorkflowRunsLike,
    Protocol,
):
    @property
    def dry_run(self) -> bool: ...

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
        long_call: bool = False,
    ) -> Any: ...

    def ci_fleet_client(self) -> GitHubClient: ...

    def branch_protection(self, base: str) -> dict[str, Any] | None: ...

    def pr_ready(self, number: int) -> GitHubRunResult: ...

    def pr_close(self, number: int) -> GitHubRunResult: ...

    def pr_reopen(self, number: int) -> GitHubRunResult: ...

    def push_empty_commit(self, branch: str) -> GitHubRunResult: ...


def label_names(item: dict[str, Any]) -> set[str]:
    labels = item.get("labels") or []
    names: set[str] = set()
    for label in labels:
        if isinstance(label, dict) and label.get("name"):
            names.add(str(label["name"]))
        elif isinstance(label, str):
            names.add(label)
    return names


_CLOSING_KEYWORD_DEFANG_RE = re.compile(
    r"(" + _CLOSING_KEYWORDS_ALT + r")(\s+)#(\d+)", flags=re.IGNORECASE
)


def defang_closing_keywords(text: str) -> str:
    return _CLOSING_KEYWORD_DEFANG_RE.sub(r"\g<1>\g<2>issue \g<3>", text)


def build_branch_issue_validator(
    gh: GitHubLike,
) -> Callable[[int], bool] | None:
    try:
        open_issues = gh.issue_list(state="open")
    except Exception:
        return None
    return build_branch_issue_validator_from_issues(open_issues)


def build_branch_issue_validator_from_issues(
    open_issues: Iterable[dict[str, Any]],
) -> Callable[[int], bool]:
    open_numbers = frozenset(int(i["number"]) for i in open_issues if i.get("number") is not None)
    return lambda n: n in open_numbers


def is_transient_repo_resolution_failure(error: str) -> bool:
    return "could not resolve to a repository" in error.lower()


_is_transient_gh_error = is_transient_network_error


def is_infrastructure_failure(job: dict[str, Any], annotations: list[dict[str, Any]]) -> bool:
    from .checks import is_infra_blocked_check
    from .config import InfraBlockedConfig

    return is_infra_blocked_check(job, annotations, InfraBlockedConfig())


def cancel_superseded_runs(
    gh: GitHubLike,
    default_branch: str,
    workflow_name: str,
) -> dict[str, Any]:
    result = {
        "total_queued": 0,
        "kept": 0,
        "cancelled": 0,
        "cancelled_run_ids": [],
        "errors": [],
    }

    if not workflow_name:
        result["errors"].append("workflow_name is empty - cannot cancel runs")
        return result

    try:
        runs = gh.workflow_runs_on_branch(
            workflow_name,
            default_branch,
            status="queued",
            limit=100,
        )

        if isinstance(runs, GitHubRunResult):
            if not runs.ok or not isinstance(runs.value, list):
                result["errors"].append(
                    f"Expected list from gh run list, got {type(runs.value)} (error: {runs.error})"
                )
                return result
            runs_list = runs.value
        else:
            if not isinstance(runs, list):
                result["errors"].append(f"Expected list from gh run list, got {type(runs)}")
                return result
            runs_list = runs

        superseded = plan_superseded_cancels(runs_list)
        result["total_queued"] = superseded.total_queued
        result["kept"] = 0 if superseded.keep is None else 1

        for run in superseded.cancel:
            run_id = run.get("databaseId")
            if not isinstance(run_id, int):
                result["errors"].append(f"Run missing databaseId: {run}")
                continue

            try:
                cancel_result = gh.workflow_run_command(run_id, "cancel")
                if cancel_result.ok:
                    result["cancelled_run_ids"].append(run_id)
                    result["cancelled"] += 1
                else:
                    result["errors"].append(f"Failed to cancel run {run_id}")
            except GitHubError as e:
                result["errors"].append(f"Failed to cancel run {run_id}: {e}")

    except GitHubError as e:
        result["errors"].append(f"GitHub API error: {e}")

    return result
