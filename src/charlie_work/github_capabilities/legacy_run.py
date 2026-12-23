from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from ci_fleet.github import GitHubError

from ..github_transport.capability import capability_scope
from ..github_transport.json_read import JsonRead
from ..github_transport.legacy_argv import request_for_argv
from ..github_transport.outcome import FailureKind, Outcome, TransportFailure
from ..github_transport.pagination import paginate_rest
from ..github_transport.request import RestRequest
from ._outcome import expect_json, expect_ok, to_run_result

if TYPE_CHECKING:
    from ..github import GitHub


def run_legacy(
    gh: "GitHub",
    args: list[str],
    *,
    json_output: bool,
    allow_failure: bool,
    long_call: bool,
) -> Any:
    command = " ".join(["gh", *args])
    transport = gh._transport_v2
    translated = request_for_argv(args, long_call=long_call)
    if translated is None:
        raise GitHubError(f"unsupported argv for GitHub.run: {command}")
    request = translated.request
    if gh.dry_run and request.is_mutation:
        return [] if json_output else "DRY-RUN: " + command
    outcome: Outcome
    scope = (
        capability_scope("gh." + "_".join(args[:2]))
        if len(args) >= 2 and args[0] != "api"
        else nullcontext()
    )
    with scope:
        if isinstance(request, JsonRead):
            try:
                owner, name = gh._repo_owner_name()
            except GitHubError as exc:
                outcome = TransportFailure(
                    FailureKind.ADAPTER_DEFECT, f"{type(exc).__name__}: {exc}", "guard"
                )
            else:
                outcome = request.execute(transport, owner, name)
        elif translated.paginate and isinstance(request, RestRequest):
            outcome = paginate_rest(transport, request)
        else:
            outcome = transport.send(request)
    if allow_failure:
        return to_run_result(outcome, json_output=json_output, command=command)
    if json_output:
        return expect_json(outcome, command=command)
    return expect_ok(outcome, command=command)
