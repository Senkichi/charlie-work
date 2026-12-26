"""Capability collaborators for the ``GitHub`` facade.

Track 2 of the god-object paydown campaign (issue #1585; design doc
``docs/design/2026-09-03-github-class-mikado-graph-and-protocol-segmentation.md``).
Each module holds one capability's collaborator class plus (except
``transport``) the ``@runtime_checkable`` sub-protocol declaring that
capability's slice of ``GitHubLike``. ``charlie_work.github`` builds its
``_ROUTES`` delegation table and the redeclared ``GitHubLike`` union from
these exports.

L01 (this leaf) is pure infrastructure: every collaborator class below is
still empty, and every sub-protocol's signatures are copied verbatim from
the (still monolithic) ``GitHub`` implementation. No method body has moved.
"""

from __future__ import annotations

from ._base import (
    GitHubRunResult,
    RUN_LIST_FIELDS,
    _LIST_LIMIT,
)
from .checks import PR_CHECKS_FIELDS, Checks, ChecksLike, _job_id_from_link
from .circuit_breaker import CircuitBreakerState, GhFailureClass, classify_gh_failure
from .circuit_breaker_transport import build_circuit_breaker_state
from .comments import Comments, CommentsLike
from .diagnostics import Diagnostics, DiagnosticsLike, FieldListCheck
from .issues import (
    ISSUE_LIST_FIELDS,
    ISSUE_VIEW_FIELDS,
    Issues,
    IssuesLike,
    get_github_issue_dependencies,
)
from .labels import LABEL_LIST_FIELDS, Labels, LabelsLike
from .listings import Listings, ListingsLike
from .lookups import Lookups, LookupsLike
from .merge_branch import _ADMIN_FLAG, _STRATEGY_FLAGS, MergeBranch, MergeBranchLike
from .pull_requests import (
    MERGED_PR_LIST_FIELDS,
    MergedPRSearchResult,
    PR_LIST_FIELDS,
    PR_VIEW_FIELDS,
    PullRequests,
    PullRequestsLike,
    _pr_number_from_url,
)
from .repo_meta import RepoMeta, RepoMetaLike
from .timeline import Timeline, TimelineLike
from .transport import (
    RECONCILE_ISSUE_FIELDS,
    RECONCILE_PR_FIELDS,
    Transport,
)
from .workflow_runs import RunCommand, WorkflowRuns, WorkflowRunsLike

__all__ = [
    "Checks",
    "ChecksLike",
    "CircuitBreakerState",
    "Comments",
    "CommentsLike",
    "Diagnostics",
    "DiagnosticsLike",
    "FieldListCheck",
    "GhFailureClass",
    "GitHubRunResult",
    "ISSUE_LIST_FIELDS",
    "ISSUE_VIEW_FIELDS",
    "Issues",
    "IssuesLike",
    "LABEL_LIST_FIELDS",
    "Labels",
    "LabelsLike",
    "Listings",
    "ListingsLike",
    "Lookups",
    "LookupsLike",
    "MERGED_PR_LIST_FIELDS",
    "MergeBranch",
    "MergeBranchLike",
    "MergedPRSearchResult",
    "PR_CHECKS_FIELDS",
    "PR_LIST_FIELDS",
    "PR_VIEW_FIELDS",
    "PullRequests",
    "PullRequestsLike",
    "RECONCILE_ISSUE_FIELDS",
    "RECONCILE_PR_FIELDS",
    "RUN_LIST_FIELDS",
    "RepoMeta",
    "RepoMetaLike",
    "RunCommand",
    "Timeline",
    "TimelineLike",
    "Transport",
    "WorkflowRuns",
    "WorkflowRunsLike",
    "_ADMIN_FLAG",
    "_LIST_LIMIT",
    "_STRATEGY_FLAGS",
    "_job_id_from_link",
    "_pr_number_from_url",
    "build_circuit_breaker_state",
    "classify_gh_failure",
    "get_github_issue_dependencies",
]
