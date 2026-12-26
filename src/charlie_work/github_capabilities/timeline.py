from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from ..github_transport.capability import capability_name, capability_scope
from ..github_transport.pagination import paginate_rest
from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator
from ._outcome import to_run_result


@runtime_checkable
class TimelineLike(Protocol):
    def issue_timeline_events(self, number: int) -> list[dict[str, Any]] | None: ...


class Timeline(CapabilityCollaborator):
    def issue_timeline_events(self, number: int) -> list[dict[str, Any]] | None:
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
