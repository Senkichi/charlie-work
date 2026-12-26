"""LocalFileGitHub's answers for operations that need a GitHub remote.

Later units add one null mixin per new sub-protocol here, each mirroring
exactly one sub-protocol and holding only null answers, never logic. The
sanctioned pattern is the "compose into the class (delegation or mixin)"
redirect in ``src/charlie_work/attachment_contracts/redirect.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from ci_fleet.github import GitHubError

from charlie_work.github_capabilities._base import GitHubRunResult
from charlie_work.github_capabilities._field_probes import field_list_probes
from charlie_work.github_capabilities.diagnostics import FieldListCheck
from charlie_work.github_capabilities.transport import RECONCILE_ISSUE_FIELDS, RECONCILE_PR_FIELDS
from charlie_work.github_capabilities.workflow_runs import RunCommand

NO_REMOTE = "local-file issue source: this repo has no GitHub remote"


def no_remote_result() -> GitHubRunResult:
    return GitHubRunResult(ok=False, returncode=1, stdout="", stderr="", error=NO_REMOTE)


def refuse_no_remote(op: str) -> NoReturn:
    raise GitHubError(f"{NO_REMOTE} ({op})")


@dataclass(frozen=True)
class NoRemoteCiFleetClient:
    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
    ) -> Any:
        if allow_failure:
            return no_remote_result()
        refuse_no_remote("gh " + " ".join(args[:2]))


class NoRemoteCiFleet:
    def ci_fleet_client(self) -> NoRemoteCiFleetClient:
        return NoRemoteCiFleetClient()


class NoRemoteWorkflowRuns:
    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult:
        return no_remote_result()

    def workflow_runs_on_branch(
        self,
        workflow: str,
        branch: str,
        *,
        status: str | None = None,
        event: str | None = None,
        limit: int = 100,
    ) -> GitHubRunResult:
        return no_remote_result()

    def workflow_run(self, run_id: int) -> dict[str, Any] | None:
        return None

    def actions_job_log(self, job_id: int) -> str | None:
        return None


class NoRemoteTimeline:
    def issue_timeline_events(self, number: int) -> list[dict[str, Any]] | None:
        return None


class NoRemoteDiagnostics:
    def auth_status(self) -> GitHubRunResult:
        return no_remote_result()

    def field_list_report(self) -> tuple[FieldListCheck, ...]:
        probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)
        unavailable = no_remote_result().error or NO_REMOTE
        return tuple(
            FieldListCheck(constant, len(fields.split(",")), unavailable=unavailable)
            for constant, fields, _probe in probes
        )


class NoRemoteLookups:
    def issue_blocked_by(self, issue_number: int) -> GitHubRunResult:
        return no_remote_result()

    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult:
        return no_remote_result()

    def pr_merge_state(self, pr_number: int) -> GitHubRunResult:
        return no_remote_result()

    def issue_state(self, issue_number: int) -> GitHubRunResult:
        return no_remote_result()


class NoRemoteListings:
    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        refuse_no_remote("all_pull_requests")

    def all_issues(self) -> list[dict[str, Any]]:
        refuse_no_remote("all_issues")
