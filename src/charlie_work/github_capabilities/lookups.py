from __future__ import annotations

from typing import Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..github_transport.capability import capability_name, capability_scope
from ..github_transport.json_read import JsonRead
from ..github_transport.outcome import FailureKind, Outcome, TransportFailure
from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._outcome import to_run_result
from ._send import send_result

_HEAD_PR_FIELDS = "number"
_MERGE_STATE_FIELDS = "state,mergedAt,headRefOid"
_ISSUE_STATE_FIELDS = "state"


def head_prs_read(branch: str) -> JsonRead:
    return JsonRead("pr", "list", _HEAD_PR_FIELDS, state="all", head=branch, limit=30)


def merge_state_read(pr_number: int) -> JsonRead:
    return JsonRead("pr", "view", _MERGE_STATE_FIELDS, number=pr_number)


def issue_state_read(issue_number: int) -> JsonRead:
    return JsonRead("issue", "view", _ISSUE_STATE_FIELDS, number=issue_number)


def _read_value(collab: CapabilityCollaborator, read: JsonRead) -> GitHubRunResult:
    outcome: Outcome
    try:
        owner, name = collab._repo_owner_name()
    except GitHubError as exc:
        outcome = TransportFailure(
            FailureKind.ADAPTER_DEFECT, f"{type(exc).__name__}: {exc}", "guard"
        )
    else:
        with capability_scope(capability_name(collab)):
            outcome = read.execute(collab._transport_v2, owner, name)
    return to_run_result(outcome, json_output=True, command=read.describe())


@runtime_checkable
class LookupsLike(Protocol):
    def issue_blocked_by(self, issue_number: int) -> GitHubRunResult: ...

    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult: ...

    def pr_merge_state(self, pr_number: int) -> GitHubRunResult: ...

    def issue_state(self, issue_number: int) -> GitHubRunResult: ...


class Lookups(CapabilityCollaborator):
    def issue_blocked_by(self, issue_number: int) -> GitHubRunResult:
        return send_result(
            self,
            RestRequest(
                "GET",
                f"repos/{{owner}}/{{repo}}/issues/{issue_number}/dependencies/blocked_by",
            ),
            json_output=True,
        )

    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult:
        return _read_value(self, head_prs_read(branch))

    def pr_merge_state(self, pr_number: int) -> GitHubRunResult:
        return _read_value(self, merge_state_read(pr_number))

    def issue_state(self, issue_number: int) -> GitHubRunResult:
        return _read_value(self, issue_state_read(issue_number))
