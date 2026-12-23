from __future__ import annotations

import logging
from typing import Any, Callable

import charlie_work.workflow as _wf
from charlie_work.github import (
    GitHubError,
    build_branch_issue_validator,
    get_github_issue_dependencies,
    parse_blockers,
)
from charlie_work.instrumentation import query_events
from charlie_work.local_issues import drain_patch_equiv_satisfied
from charlie_work.state import StateLockBusy

logger = logging.getLogger(__name__)


def _make_branch_issue_validator(self) -> Callable[[int], bool] | None:
    return build_branch_issue_validator(self.gh)


def _prefetch_blocker_data(self, issues: list[dict[str, Any]]) -> None:
    issue_numbers = [int(issue["number"]) for issue in issues]
    if not issue_numbers:
        return

    if hasattr(self.gh, "issue_dependencies"):
        try:
            deps_by_number = self.gh.issue_dependencies(issue_numbers)
        except (GitHubError, OSError, ValueError, TypeError):
            deps_by_number = {
                number: get_github_issue_dependencies(self.gh, number) for number in issue_numbers
            }
    else:
        deps_by_number = {
            number: get_github_issue_dependencies(self.gh, number) for number in issue_numbers
        }

    all_blockers: set[int] = set()
    for issue in issues:
        issue_number = int(issue["number"])
        all_blockers.update(parse_blockers(issue.get("body", "")))
        all_blockers.update(deps_by_number.get(issue_number, []))

    if all_blockers:
        self.gh.are_issues_open(sorted(all_blockers))


def _drain_local_blocker_patch_equiv(self) -> None:
    pending = drain_patch_equiv_satisfied(self.gh)
    if not pending:
        return
    try:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            emitted = False
            for issue_number, (branches, base) in sorted(pending.items()):
                if query_events(
                    self.paths.state_file,
                    kind="local_blocker_satisfied_by_patch_equivalence",
                    issue_number=issue_number,
                ):
                    continue
                state = self._record_event(
                    state,
                    "local_blocker_satisfied_by_patch_equivalence",
                    {
                        "issue_number": issue_number,
                        "branch": branches[0],
                        "branches": list(branches),
                        "base": base,
                    },
                )
                emitted = True
            if emitted:
                self.write_gate.save_state(state)
    except (OSError, ValueError, StateLockBusy) as exc:
        logger.warning(
            "could not record local_blocker_satisfied_by_patch_equivalence for %d issue(s): %s",
            len(pending),
            exc,
        )
