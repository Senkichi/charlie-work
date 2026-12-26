from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.atomic_write import write_json_atomic
from charlie_work.github_capabilities.cross_repo_blockers import CrossRepoBlocker
from charlie_work.paths import ResolvedLayout
from charlie_work.workflow_delegation import as_property, as_staticmethod


@as_staticmethod
def _write_json(path: Path, value: Any) -> None:
    write_json_atomic(path, value)


@as_staticmethod
def _is_dead_blocker(
    blocker_number: int,
    state: dict[str, Any],
    pr_by_issue: dict[int, dict[str, Any]],
) -> bool:
    if isinstance(blocker_number, CrossRepoBlocker):
        return False
    issue_entry = state.get("issues", {}).get(str(blocker_number), {})
    if isinstance(issue_entry, dict) and issue_entry.get("status") == "escalated":
        return True
    pr = pr_by_issue.get(blocker_number)
    if pr is not None:
        pr_number = pr.get("number")
        if pr_number is not None:
            pr_state = state.get("prs", {}).get(str(pr_number), {})
            pr_status = pr_state.get("status")
            if pr_status == "escalated":
                return True
            if pr_status == "janitor_blocked":
                if pr_state.get("is_missing_checks_only_block") and not pr_state.get(
                    "ci_run_never_created_head"
                ):
                    return False
                return True
    return False


@as_property
def layout(self) -> ResolvedLayout:
    return self._layout
