"""The provisioning-hand-off client: the one ``gh`` client that can mint runner tokens.

``ci_fleet`` mints a runner registration token (``provision_runner``) and a
remove token (``scale_down_idle_runners`` -> ``gracefully_remove_runner``) by
calling ``gh.run(["api", "-X", "POST", <route>], json_output=True)`` on the
client charlie-work hands it. The shared gh-argv table
(``github_transport.legacy_argv``) fails closed on every flag-led argument --
the right answer for every caller except ``ci_fleet``'s provisioning code --
so the two token-mint POSTs have no row and ``GitHub.run`` raises
``GitHubError("unsupported argv ...")`` for them.

``ProvisioningGitHubClient`` is the provisioning-only exception, constructed
inline at the provisioning and scale-down hand-off sites and nowhere else
(pinned by the census test in ``tests/test_ci_fleet_provisioning_client.py``).
Every allocation and observation hand-off passes the read-only Edge client,
so allocation can never mint through charlie-work. Everything this client
does not explicitly accept -- every other argv, and every wrapped client with
no guarded transport -- is relayed to the wrapped client's Edge client. Reads
render exactly as the wrapped ``run`` did, and every unsupported or mutating
spelling raises there.

The minted value is a credential: this module never caches, logs or writes
it. The response travels from ``transport.send`` to the same outcome
renderers ``run_legacy`` uses and straight back to ``ci_fleet``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .github_capabilities._outcome import expect_json, expect_ok, to_run_result
from .github_transport.capability import capability_scope
from .github_transport.request import RestRequest

# The literal argv tuples ci_fleet's minting helpers send, placeholder
# spelling included. No other spelling of either POST is accepted.
_MINT_ARGV = frozenset(
    {
        ("api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/registration-token"),
        ("api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/remove-token"),
    }
)


@dataclass(frozen=True)
class ProvisioningGitHubClient:
    """A ``ci_fleet.github.GitHubClient`` that accepts the two token-mint POSTs.

    Reads and every other non-mint argv relay through the wrapped client's
    Edge client; only the two token-mint POSTs are sent through the wrapped
    client's guarded transport. Bound inline at the provisioning/scale-down
    hand-off sites only; every other hand-off passes the Edge client, so a mint attempted
    outside provisioning is refused: the registration mint raises
    ``GitHubError``, and ``mint_remove_token`` returns the refusal as
    ``(False, message)``.
    """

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
            # The shape run_legacy returns for a suppressed mutation; ci_fleet
            # reads the non-dict result as a mint failure value.
            return [] if json_output else "DRY-RUN: " + command
        # The guarded transport fills {owner}/{repo} and applies the mutation
        # retry rule (retry only on provably pre-send failures), so a mint is
        # never re-sent after it may have been served.
        with capability_scope("ci_fleet.runner_token_mint"):
            outcome = transport.send(RestRequest("POST", args[3]))
        if allow_failure:
            return to_run_result(outcome, json_output=json_output, command=command)
        if json_output:
            return expect_json(outcome, command=command)
        return expect_ok(outcome, command=command)
