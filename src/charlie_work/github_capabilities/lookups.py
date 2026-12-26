from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._send import send_result


@runtime_checkable
class LookupsLike(Protocol):
    def issue_blocked_by(self, issue_number: int) -> GitHubRunResult: ...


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
