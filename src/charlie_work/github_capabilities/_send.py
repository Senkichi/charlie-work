from __future__ import annotations

from typing import Any

from ..github_transport.capability import capability_name, capability_scope
from ..github_transport.json_read import JsonRead
from ..github_transport.outcome import Outcome, Response
from ..github_transport.request import CliRequest, GraphQLRequest, RestRequest
from ._base import GitHubRunResult
from ._field_list_stamp import check_real_call
from ._outcome import expect_json, expect_ok, failure_text, is_success, to_run_result

AnyTypedRequest = RestRequest | GraphQLRequest | CliRequest


def send(collab: Any, request: AnyTypedRequest) -> Outcome:
    with capability_scope(capability_name(collab)):
        return collab._transport_v2.send(request)


def send_ok(collab: Any, request: AnyTypedRequest) -> bool:
    return is_success(send(collab, request))


def send_text(collab: Any, request: AnyTypedRequest) -> str:
    return expect_ok(send(collab, request), command=request.describe())


def send_json(collab: Any, request: AnyTypedRequest) -> Any:
    return expect_json(send(collab, request), command=request.describe())


def send_result(
    collab: Any, request: AnyTypedRequest, *, json_output: bool = False
) -> GitHubRunResult:
    return to_run_result(
        send(collab, request), json_output=json_output, command=request.describe()
    )


def send_graphql(collab: Any, request: GraphQLRequest) -> tuple[Any, str | None]:
    outcome = send(collab, request)
    if not isinstance(outcome, Response) or not 200 <= outcome.status < 300:
        return None, failure_text(outcome)
    try:
        body = outcome.json()
    except ValueError:
        return None, "GraphQL response was not JSON"
    if outcome.ok:
        return body, None
    return body, failure_text(outcome)


def send_read(collab: Any, read: JsonRead) -> Outcome:
    owner, name = collab._repo_owner_name()
    with capability_scope(capability_name(collab)):
        outcome = read.execute(collab._transport_v2, owner, name)
    check_real_call(collab, owner, name, outcome)
    return outcome


def read_json(collab: Any, read: JsonRead) -> Any:
    return expect_json(send_read(collab, read), command=read.describe())


def read_result(collab: Any, read: JsonRead) -> GitHubRunResult:
    return to_run_result(send_read(collab, read), json_output=True, command=read.describe())


def status_of(outcome: Outcome) -> int | None:
    return outcome.status if isinstance(outcome, Response) else None


__all__ = [
    "send",
    "send_graphql",
    "read_json",
    "read_result",
    "send_json",
    "send_ok",
    "send_read",
    "send_result",
    "send_text",
    "status_of",
]
