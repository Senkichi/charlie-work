from __future__ import annotations

import re
from typing import Any, Protocol, runtime_checkable

from ..checks import _run_id_from_link
from ..github_transport.guarded import GuardedTransport
from ..github_transport.json_read import JsonRead
from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._send import read_result, send_result

_DEFAULT_GRAPHQL_RATE_LIMIT_THRESHOLD = 1500
_RATE_WINDOW_MAX_AGE_SECONDS = 60.0

PR_CHECKS_FIELDS = "name,state,bucket,link"

_ACTIONS_JOB_LINK_RE = re.compile(r"/actions/runs/\d+/job/(\d+)")


# 1588; design doc Section 5, L04). Its body is unchanged -- do not edit the
def _job_id_from_link(link: str | None) -> int | None:
    if not link:
        return None
    match = _ACTIONS_JOB_LINK_RE.search(link)
    if not match:
        return None
    return int(match.group(1))


@runtime_checkable
class ChecksLike(Protocol):
    def pr_checks(self, number: int) -> list[dict[str, Any]] | None: ...

    def check_run(self, check_run_id: int) -> dict[str, Any] | None: ...

    def check_run_annotations(self, check_run_id: int) -> list[dict[str, Any]]: ...

    def commit_check_runs(self, sha: str) -> list[dict[str, Any]] | None: ...

    def actions_job(self, job_id: int) -> dict[str, Any] | None: ...

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None: ...

    def workflow_runs_for_check_suite(
        self, check_suite_id: int
    ) -> list[dict[str, Any]] | None: ...

    def check_graphql_rate_limit(self, threshold: int = ...) -> tuple[bool, int, int | None]: ...


class Checks(CapabilityCollaborator):
    def check_graphql_rate_limit(
        self, threshold: int = _DEFAULT_GRAPHQL_RATE_LIMIT_THRESHOLD
    ) -> tuple[bool, int, int | None]:
        transport = self._transport_v2
        if isinstance(transport, GuardedTransport):
            window = transport.fresh_rate_window("graphql", _RATE_WINDOW_MAX_AGE_SECONDS)
            if window is not None:
                return (window.remaining >= threshold, window.remaining, window.reset_epoch)
        result = send_result(self, RestRequest.of("GET", "rate_limit"), json_output=True)
        data: dict[str, Any] | None = None
        if isinstance(result, GitHubRunResult):
            if not result.ok or not isinstance(result.value, dict):
                return (True, 0, None)
            data = result.value
        elif isinstance(result, dict):
            data = result
        else:
            return (True, 0, None)

        resources = data.get("resources")
        if not isinstance(resources, dict):
            return (True, 0, None)
        graphql = resources.get("graphql")
        if not isinstance(graphql, dict):
            return (True, 0, None)

        try:
            remaining = int(graphql.get("remaining", 0))
            reset_at = graphql.get("reset")
            reset_at = int(reset_at) if reset_at is not None else None
        except (TypeError, ValueError):
            return (True, 0, None)

        return (remaining >= threshold, remaining, reset_at)

    def pr_checks(self, number: int) -> list[dict[str, Any]] | None:
        result = read_result(self, JsonRead("pr", "checks", PR_CHECKS_FIELDS, number=number))
        if not result.ok or not isinstance(result.value, list):
            return None
        return [
            {
                **check,
                "databaseId": _job_id_from_link(check.get("link")),
                "runId": _run_id_from_link(check.get("link")),
            }
            for check in result.value
        ]

    def actions_job(self, job_id: int) -> dict[str, Any] | None:
        result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}"),
            json_output=True,
        )
        if isinstance(result, GitHubRunResult):
            return result.value if result.ok and isinstance(result.value, dict) else None
        return result if isinstance(result, dict) else None

    def check_run(self, check_run_id: int) -> dict[str, Any] | None:
        result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/check-runs/{check_run_id}"),
            json_output=True,
        )
        if isinstance(result, GitHubRunResult):
            return result.value if result.ok and isinstance(result.value, dict) else None
        return result if isinstance(result, dict) else None

    def check_run_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        result = send_result(
            self,
            RestRequest.of(
                "GET", f"repos/{{owner}}/{{repo}}/check-runs/{check_run_id}/annotations"
            ),
            json_output=True,
        )
        if isinstance(result, GitHubRunResult):
            return result.value if result.ok and isinstance(result.value, list) else []
        return result if isinstance(result, list) else []

    def commit_check_runs(self, sha: str) -> list[dict[str, Any]] | None:
        result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs"),
            json_output=True,
        )
        value = result.value if isinstance(result, GitHubRunResult) and result.ok else None
        if not isinstance(value, dict):
            return None
        check_runs = value.get("check_runs")
        return check_runs if isinstance(check_runs, list) else None

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        result = send_result(
            self,
            RestRequest.of(
                "GET", "repos/{owner}/{repo}/actions/runs", query={"head_sha": head_sha}
            ),
            json_output=True,
        )
        value = result.value if isinstance(result, GitHubRunResult) and result.ok else None
        if not isinstance(value, dict):
            return None
        runs = value.get("workflow_runs")
        return runs if isinstance(runs, list) else None

    def workflow_runs_for_check_suite(self, check_suite_id: int) -> list[dict[str, Any]] | None:
        result = send_result(
            self,
            RestRequest.of(
                "GET",
                "repos/{owner}/{repo}/actions/runs",
                query={"check_suite_id": check_suite_id},
            ),
            json_output=True,
        )
        value = result.value if isinstance(result, GitHubRunResult) and result.ok else None
        if not isinstance(value, dict):
            return None
        runs = value.get("workflow_runs")
        return runs if isinstance(runs, list) else None
