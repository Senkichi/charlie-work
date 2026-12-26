"""Issue/PR timeline capability: label-application event inspection."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from ..github_transport.capability import capability_name, capability_scope
from ..github_transport.pagination import paginate_rest
from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator
from ._outcome import to_run_result


@runtime_checkable
class TimelineLike(Protocol):
    """Structural interface for issue/PR timeline reads."""

    def issue_timeline_events(self, number: int) -> list[dict[str, Any]] | None: ...


class Timeline(CapabilityCollaborator):
    """Issue/PR timeline read capability collaborator."""

    def issue_timeline_events(self, number: int) -> list[dict[str, Any]] | None:
        """Every timeline event for an issue or pull request, or ``None`` on failure.

        REST ``GET /repos/{owner}/{repo}/issues/{number}/timeline`` (pull
        requests are issues for this endpoint), followed through every page.
        Errors are values, mirroring ``workflow_runs_for_head``: ``None`` means
        the read failed, never that the timeline is empty.
        """
        request = RestRequest.of(
            "GET",
            f"repos/{{owner}}/{{repo}}/issues/{number}/timeline",
            query={"per_page": 100},
        )
        with capability_scope(capability_name(self)):
            outcome = paginate_rest(self._transport_v2, request)
        result = to_run_result(outcome, json_output=True, command=request.describe())
        events = result.value if result.ok else None
        return events if isinstance(events, list) else None
