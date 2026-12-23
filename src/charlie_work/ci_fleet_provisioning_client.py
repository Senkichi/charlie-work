from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .github_capabilities._outcome import expect_json, expect_ok, to_run_result
from .github_transport.capability import capability_scope
from .github_transport.request import RestRequest

_MINT_ARGV = frozenset(
    {
        ("api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/registration-token"),
        ("api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/remove-token"),
    }
)


@dataclass(frozen=True)
class ProvisioningGitHubClient:
    gh: Any

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
    ) -> Any:
        transport = getattr(self.gh, "_transport_v2", None)
        if transport is None or tuple(args) not in _MINT_ARGV:
            return self.gh.ci_fleet_client().run(
                args, json_output=json_output, allow_failure=allow_failure
            )
        command = " ".join(["gh", *args])
        if self.gh.dry_run:
            return [] if json_output else "DRY-RUN: " + command
        with capability_scope("ci_fleet.runner_token_mint"):
            outcome = transport.send(RestRequest("POST", args[3]))
        if allow_failure:
            return to_run_result(outcome, json_output=json_output, command=command)
        if json_output:
            return expect_json(outcome, command=command)
        return expect_ok(outcome, command=command)
