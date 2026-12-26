"""Workflow-runs capability: named workflow-run operations."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..github_transport.capability import capability_name, capability_scope
from ..github_transport.json_read import RunListRead
from ..github_transport.outcome import FailureKind, TransportFailure
from ..github_transport.request import RestRequest
from ._base import RUN_LIST_FIELDS, CapabilityCollaborator, GitHubRunResult
from ._outcome import to_run_result
from ._send import send_json, send_result

RunCommand = Literal["rerun", "rerun_failed", "cancel"]

_SUFFIXES: dict[RunCommand, str] = {
    "rerun": "rerun",
    "rerun_failed": "rerun-failed-jobs",
    "cancel": "cancel",
}

WORKFLOW_RUN_ROW_FIELDS = RUN_LIST_FIELDS + ",headSha"


@runtime_checkable
class WorkflowRunsLike(Protocol):
    """Structural interface for workflow-run operations."""

    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult: ...

    def workflow_runs_on_branch(
        self,
        workflow: str,
        branch: str,
        *,
        status: str | None = None,
        event: str | None = None,
        limit: int = 100,
    ) -> GitHubRunResult: ...

    def workflow_run(self, run_id: int) -> dict[str, Any] | None: ...

    def actions_job_log(self, job_id: int) -> str | None: ...


class WorkflowRuns(CapabilityCollaborator):
    """Workflow-run capability collaborator.

    Command failures, including refusals such as "already running", come back
    as ``ok=False`` with GitHub's message in ``error``. A command dry-run
    comes back as ``ok=True`` without a request. Only an unknown ``command``
    raises.
    """

    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult:
        try:
            suffix = _SUFFIXES[command]
        except KeyError:
            raise ValueError(f"unknown workflow run command: {command!r}") from None
        return send_result(
            self,
            RestRequest(
                "POST",
                f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/{suffix}",
            ),
        )

    def workflow_runs_on_branch(
        self,
        workflow: str,
        branch: str,
        *,
        status: str | None = None,
        event: str | None = None,
        limit: int = 100,
    ) -> GitHubRunResult:
        read = RunListRead(
            fields=WORKFLOW_RUN_ROW_FIELDS,
            workflow=workflow,
            branch=branch,
            status=status,
            event=event,
            limit=limit,
        )
        with capability_scope(capability_name(self)):
            try:
                owner, name = self._owner._repo_owner_name()
            except GitHubError as exc:
                outcome = TransportFailure(
                    FailureKind.ADAPTER_DEFECT, f"{type(exc).__name__}: {exc}", "guard"
                )
            else:
                outcome = read.execute(self._transport_v2, owner, name)
        return to_run_result(outcome, json_output=True, command="workflow_runs_on_branch")

    def workflow_run(self, run_id: int) -> dict[str, Any] | None:
        result = send_result(
            self,
            RestRequest("GET", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}"),
            json_output=True,
        )
        return result.value if result.ok and isinstance(result.value, dict) else None

    def actions_job_log(self, job_id: int) -> str | None:
        result = send_result(
            self,
            RestRequest(
                "GET",
                f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs",
                follow_redirect=True,
            ),
        )
        return result.value if result.ok and isinstance(result.value, str) else None

    def self_hosted_runners(self) -> dict[str, Any]:
        return send_json(self, RestRequest("GET", "repos/{owner}/{repo}/actions/runners"))
