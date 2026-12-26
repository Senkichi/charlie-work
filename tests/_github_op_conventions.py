"""The declared failure convention of each named GitHub operation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from unittest.mock import MagicMock

from ci_fleet.github import GitHubError

from charlie_work.github_capabilities._base import GitHubRunResult

Convention = Literal["value", "none", "rows"]


@dataclass(frozen=True)
class OpConvention:
    convention: Convention
    args: tuple[Any, ...] = ()
    kwargs: tuple[tuple[str, Any], ...] = ()


# One row per named operation, keyed by its ``GitHubLike`` member name; each
# later unit adds its own rows.
OP_CONVENTIONS: dict[str, OpConvention] = {
    "workflow_run_command": OpConvention("value", (7, "rerun")),
    "workflow_runs_on_branch": OpConvention("value", ("CI", "main")),
    "workflow_run": OpConvention("none", (7,)),
    "actions_job_log": OpConvention("none", (9,)),
    "issue_timeline_events": OpConvention("none", (7,)),
    "issue_blocked_by": OpConvention("value", (9,)),
    "pr_numbers_for_head": OpConvention("value", ("agent/issue-7-x",)),
    "pr_merge_state": OpConvention("value", (7,)),
    "issue_state": OpConvention("value", (7,)),
    "all_pull_requests": OpConvention("rows"),
    "all_issues": OpConvention("rows"),
    "pr_discussion": OpConvention("none", (7,)),
    "auth_status": OpConvention("value"),
}


def check_convention(op: str, convention: Convention, call: Callable[[], Any]) -> None:
    """Assert one failed operation call keeps its declared convention.

    The none convention is fail-open against a MagicMock by design, so only
    value and rows members get that check.
    """
    try:
        result = call()
    except GitHubError as exc:
        if convention == "rows":
            return
        raise AssertionError(f"{op}: {convention} member raised GitHubError: {exc}") from exc
    except Exception as exc:
        raise AssertionError(
            f"{op}: {convention} member raised {type(exc).__name__}: {exc}"
        ) from exc

    if convention in ("value", "rows") and (result is None or isinstance(result, MagicMock)):
        raise AssertionError(f"{op}: stale double answered {result!r} for a {convention} member")
    if convention == "value":
        if isinstance(result, GitHubRunResult) and result.ok is False:
            return
        raise AssertionError(
            f"{op}: value member answered {result!r}, not a failed GitHubRunResult"
        )
    if convention == "none":
        if result is None:
            return
        raise AssertionError(f"{op}: none member answered {result!r}, not None")
    if convention == "rows":
        raise AssertionError(
            f"{op}: rows member returned {result!r} instead of raising GitHubError"
        )
    raise AssertionError(f"{op}: unknown convention {convention!r}")
