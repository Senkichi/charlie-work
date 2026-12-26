from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl

from ci_fleet.github import GitHubError

from .github_capabilities._outcome import expect_json, expect_ok, to_run_result
from .github_transport.guarded import GitHubTransport
from .github_transport.request import RestRequest


@dataclass(frozen=True)
class CiFleetClient:
    transport: GitHubTransport

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
    ) -> Any:
        command = "gh " + " ".join(args)
        if len(args) != 2 or args[0] != "api" or not args[1] or args[1].startswith("-"):
            raise GitHubError(f"unsupported argv for CiFleetClient.run: {command}")
        route, _, query = args[1].partition("?")
        if route == "graphql":
            raise GitHubError(f"unsupported argv for CiFleetClient.run: {command}")
        try:
            request = RestRequest(
                "GET",
                route,
                query=tuple(parse_qsl(query, keep_blank_values=True)),
            )
        except ValueError as exc:
            raise GitHubError(f"unsupported argv for CiFleetClient.run: {command}") from exc
        outcome = self.transport.send(request)
        if allow_failure:
            return to_run_result(outcome, json_output=json_output, command=command)
        if json_output:
            return expect_json(outcome, command=command)
        return expect_ok(outcome, command=command)
