from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..github_transport.request import CliCommand, CliRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._send import send_result


@runtime_checkable
class DiagnosticsLike(Protocol):
    def auth_status(self) -> GitHubRunResult: ...


class Diagnostics(CapabilityCollaborator):
    def auth_status(self) -> GitHubRunResult:
        request = CliRequest(CliCommand.AUTH_STATUS)
        return send_result(self, request)
