from __future__ import annotations

from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote

from ..github_transport.capability import capability_name, capability_scope
from ..github_transport.outcome import Response
from ..github_transport.pagination import paginate_rest
from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator
from ._outcome import expect_json, is_success
from ._send import send

LABEL_LIST_FIELDS = "name"


@runtime_checkable
class LabelsLike(Protocol):
    def add_issue_label(self, number: int, label: str) -> bool: ...

    def remove_issue_label(self, number: int, label: str) -> bool: ...

    def add_pr_label(self, number: int, label: str) -> bool: ...

    def remove_pr_label(self, number: int, label: str) -> bool: ...

    def label_list(self) -> list[dict[str, Any]]: ...

    def label_create(self, label: str, color: str, description: str) -> None: ...


class Labels(CapabilityCollaborator):
    def _add_label(self, number: int, label: str) -> bool:
        request = RestRequest.of(
            "POST", f"repos/{{owner}}/{{repo}}/issues/{number}/labels", body={"labels": [label]}
        )
        return is_success(send(self, request))

    def _remove_label(self, number: int, label: str) -> bool:
        request = RestRequest.of(
            "DELETE",
            f"repos/{{owner}}/{{repo}}/issues/{number}/labels/{quote(label, safe='')}",
        )
        outcome = send(self, request)
        return is_success(outcome) or (
            isinstance(outcome, Response)
            and outcome.status == 404
            and "label does not exist" in outcome.body.lower()
        )

    def add_issue_label(self, number: int, label: str) -> bool:
        return self._add_label(number, label)

    def remove_issue_label(self, number: int, label: str) -> bool:
        return self._remove_label(number, label)

    def add_pr_label(self, number: int, label: str) -> bool:
        return self._add_label(number, label)

    def remove_pr_label(self, number: int, label: str) -> bool:
        return self._remove_label(number, label)

    def label_list(self) -> list[dict[str, Any]]:
        with capability_scope(capability_name(self)):
            outcome = paginate_rest(
                self._transport_v2,
                RestRequest.of("GET", "repos/{owner}/{repo}/labels", query={"per_page": 100}),
            )
        items = expect_json(outcome, command="GET repos/{owner}/{repo}/labels")
        return (
            [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        )

    def label_create(self, label: str, color: str, description: str) -> None:
        body = {"color": color.lstrip("#"), "description": description}
        created = send(
            self,
            RestRequest.of("POST", "repos/{owner}/{repo}/labels", body={"name": label, **body}),
        )
        if isinstance(created, Response) and created.status == 422:
            send(
                self,
                RestRequest.of(
                    "PATCH", f"repos/{{owner}}/{{repo}}/labels/{quote(label, safe='')}", body=body
                ),
            )
