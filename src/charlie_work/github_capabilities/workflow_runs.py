"""Workflow-runs capability: named workflow-run mutations."""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._send import send_result

RunCommand = Literal["rerun", "rerun_failed", "cancel"]

_SUFFIXES: dict[RunCommand, str] = {
    "rerun": "rerun",
    "rerun_failed": "rerun-failed-jobs",
    "cancel": "cancel",
}


@runtime_checkable
class WorkflowRunsLike(Protocol):
    """Structural interface for workflow-run command operations."""

    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult: ...


class WorkflowRuns(CapabilityCollaborator):
    """Workflow-run command capability collaborator.

    Failures, including refusals such as "already running", come back as
    ``ok=False`` with GitHub's message in ``error``. Dry-run comes back as
    ``ok=True`` without a request. Only an unknown ``command`` raises.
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
