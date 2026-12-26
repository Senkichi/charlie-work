from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..github_transport.request import CliCommand, CliRequest, RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._field_probes import field_list_probes, probe_verdict
from ._send import send, send_result
from .transport import RECONCILE_ISSUE_FIELDS, RECONCILE_PR_FIELDS, _scoped_execute


@dataclass(frozen=True)
class FieldListCheck:
    constant: str
    field_count: int
    rejected: tuple[str, ...] = ()
    unavailable: str = ""


@runtime_checkable
class DiagnosticsLike(Protocol):
    def auth_status(self) -> GitHubRunResult: ...

    def field_list_report(self) -> tuple[FieldListCheck, ...]: ...


class Diagnostics(CapabilityCollaborator):
    def auth_status(self) -> GitHubRunResult:
        request = CliRequest(CliCommand.AUTH_STATUS)
        return send_result(self, request)

    def field_list_report(self) -> tuple[FieldListCheck, ...]:
        probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)
        try:
            owner, name = self._repo_owner_name()
        except GitHubError as exc:
            detail = str(exc)
            return tuple(
                FieldListCheck(constant, len(fields.split(",")), unavailable=detail)
                for constant, fields, _probe in probes
            )

        checks: list[FieldListCheck] = []
        stopped = ""
        for constant, fields, probe in probes:
            field_count = len(fields.split(","))
            if stopped:
                checks.append(FieldListCheck(constant, field_count, unavailable=stopped))
                continue
            try:
                outcome = (
                    send(self, probe)
                    if isinstance(probe, RestRequest)
                    else _scoped_execute(self, probe, owner, name)
                )
            except GitHubError as exc:
                checks.append(FieldListCheck(constant, field_count, unavailable=str(exc)))
                continue
            verdict = probe_verdict(outcome)
            if verdict.rejected is not None:
                rejected = tuple(
                    field for field in fields.split(",") if field in verdict.rejected
                ) or tuple(verdict.rejected)
                checks.append(FieldListCheck(constant, field_count, rejected=rejected))
                continue
            if verdict.skip:
                stopped = verdict.detail
                checks.append(FieldListCheck(constant, field_count, unavailable=verdict.detail))
                continue
            if verdict.detail:
                checks.append(FieldListCheck(constant, field_count, unavailable=verdict.detail))
                continue
            checks.append(FieldListCheck(constant, field_count))
        return tuple(checks)
