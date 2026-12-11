<!-- Held issue draft. Waits on: GH-Q2, GH-A1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# ci_fleet runner registration and remove token mints raise 'unsupported argv' through the charlie-work GitHub client

## Decision needed

Should a charlie-work `GitHub` client mint runner registration and remove tokens for `ci_fleet`?

- **Option A (recommended):** add two exact-match rows to the gh-argv table for the two token POSTs `ci_fleet` sends. They stay mutations, so the guard suppresses them under dry-run and does not retry them after send. Every other spelling stays refused.
- **Option B:** provisioning through a charlie-work client is unsupported. Then `runner_scaling` with `runners.fleet_autoscale_prologue` should be refused at config load, or the provision and scale-down paths should report a clean failure instead of raising.

Recommendation and reasoning: Option A. `README.md` describes `runner_scaling.*` as the section that "mints tokens, extracts packages, removes directories". `tests/test_charlie_work_github_writes.py::test_token_minting_posts_do_not_retry_post_send_failures` pins the retry rule for exactly these two routes (citing issue 919), which only makes sense if they are sent. `fleet_dispatch._run_fleet_autoscale_prologue` calls `provision_runner(..., dry_run=False)` and records the result. Option B would leave a configured feature that has silently never worked. The Change and Tests below are written for Option A. Under Option B, replace them with a config-load refusal and a test that the prologue never calls `provision_runner` or `scale_down_idle_runners`.

Today, with `runners.fleet_autoscale_prologue=true` and `runner_scaling.enabled=true` (both off by default), every scale-up decision raises `GitHubError("unsupported argv for GitHub.run: gh api -X POST repos/{owner}/{repo}/actions/runners/registration-token")` out of `provision_runner`. Scale-down is worse: `ci_fleet` stops the runner's listener before it mints the remove token, so the runner is left stopped, still registered, and with its directory intact when the mint raises. The CLI paths in `runners_pool_command.py` and `runners_provision_allocate_command.py` fail the same way.

## Evidence

- `src/charlie_work/fleet_dispatch.py`, `_run_fleet_autoscale_prologue`: builds `gh = GitHub(repo_root=repo_root, runtime=config.runtime, dry_run=dry_run)` and passes it to `provision_runner(gh, config.runner_scaling, ..., dry_run=False)` and to `scale_down_idle_runners(managed_root, ..., gh, ...)`. `runners_pool_command.py` and `runners_provision_allocate_command.py` pass `ctx.gh` to the same functions.
- Installed `ci_fleet/runners.py`, `_mint_registration_token`: `gh.run(["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/registration-token"], json_output=True)`, and returns `None` for a non-dict result. `provision_runner` checks `token_data is None` and returns `ProvisioningResult(ok=False, ...)`.
- Installed `ci_fleet/runners.py`, `mint_remove_token`: the same call shape for `.../remove-token`, returning `(False, msg)` on a non-dict result. `gracefully_remove_runner` calls `stop_runner_process` before `mint_remove_token`.
- `src/charlie_work/github_transport/legacy_argv.py`, `_rest_row`: any argument starting with `-` other than `-H`/`--paginate` returns `None`, so `request_for_argv` returns `None` for `-X POST`.
- `src/charlie_work/github_capabilities/legacy_run.py`, `run_legacy`: a `None` translation raises `GitHubError(f"unsupported argv for GitHub.run: {command}")` before the dry-run check and before the guard, so neither `ci_fleet` function's failure-as-value handling ever runs.
- Reproduced: on a `make_github` client, both `_mint_registration_token(gh)` and `mint_remove_token(gh)` raise `GitHubError: unsupported argv for GitHub.run: gh api -X POST repos/{owner}/{repo}/actions/runners/...`.

## Cause

The gh-argv table fails closed on every flag-led argument. `ci_fleet` still sends its two token POSTs as `gh api -X POST <route>` argv, which has no row, so `run_legacy` raises instead of sending the request through the guard.

## Change

- In `src/charlie_work/github_transport/legacy_argv.py`, add a module-level constant:
  `_TOKEN_MINT_ROWS = frozenset({("api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/registration-token"), ("api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/remove-token")})`.
- In `request_for_argv`, directly after the `_CLI_ROWS` check, add: if `tuple(args) in _TOKEN_MINT_ROWS`, return `Translated(RestRequest("POST", args[3], long_call=long_call))` (`paginate` stays `False`). Add a one-line comment saying these are the only POST rows, they exist for `ci_fleet` provisioning, and matching is exact on the literal `{owner}/{repo}` placeholder spelling `ci_fleet` sends.
- Match exactly. `-X=POST`, `-XPOST`, `--method POST`, any extra argument, a concrete `repos/o/r/...` path, or any other method must still return `None`.
- Do not touch `run_legacy`: the dry-run branch already returns `[]` for a mutating request with `json_output=True`, so under dry-run nothing is sent and `ci_fleet` sees a failure value. The guard fills `{owner}/{repo}` via `_fill_placeholders`.
- Do not change `is_retryable` or the guard's retry policy: the existing pin keeps the no-retry-after-send rule for these routes.
- CLAUDE.md "Runner slots move by start/park": allocation must never mint a registration token. This change only lets `ci_fleet` provisioning (`provision_runner`, `gracefully_remove_runner`) mint. Do not add any mint call to allocation, parking or slot code.
- Must not change: `GitHub.run` and `request_for_argv` signatures, label strings, event kinds, `RestRequest` fields.

## Tests

Add `tests/test_ci_fleet_token_mint_rows.py`. The two mint tests, the two row tests and the dry-run test fail today with `GitHubError: unsupported argv for GitHub.run` (or a `None` translation) and must pass after the fix. The refusal cases pass today and must keep passing. All twelve cases pass against a simulated version of this change.

```python
"""ci_fleet mints runner tokens through a charlie-work ``GitHub``.

The two token POSTs ci_fleet sends must reach the guard as exact table rows:
sent as POST, suppressed under dry-run, and every other spelling still refused.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ci_fleet.runners import _mint_registration_token, mint_remove_token

from _fake_transport import FakeAdapter, make_github, ok, sent
from charlie_work.github_transport.legacy_argv import request_for_argv
from charlie_work.github_transport.request import RestRequest

_REG = "repos/{owner}/{repo}/actions/runners/registration-token"
_RM = "repos/{owner}/{repo}/actions/runners/remove-token"


def test_registration_token_mint_is_sent_as_a_post(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"token": "reg-tok"}, status=201)])
    )

    assert _mint_registration_token(gh) == {"token": "reg-tok"}
    assert [(m, r) for m, r, _ in sent(http)] == [("POST", _REG)]


def test_remove_token_mint_is_sent_as_a_post(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"token": "rm-tok"}, status=201)])
    )

    assert mint_remove_token(gh) == (True, "rm-tok")
    assert [(m, r) for m, r, _ in sent(http)] == [("POST", _RM)]


@pytest.mark.parametrize("route", [_REG, _RM])
def test_token_rows_are_mutations(route: str) -> None:
    translated = request_for_argv(["api", "-X", "POST", route])

    assert translated is not None
    assert translated.request == RestRequest("POST", route)
    assert translated.request.is_mutation is True
    assert translated.paginate is False


def test_token_mints_are_suppressed_under_dry_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True)

    assert _mint_registration_token(gh) is None
    assert mint_remove_token(gh)[0] is False
    assert http.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["api", "-X=POST", _REG],
        ["api", "-XPOST", _RM],
        ["api", "--method", "POST", _REG],
        ["api", "-X", "POST", _RM, "-f", "x=y"],
        ["api", "-X", "POST", "repos/o/r/actions/runners/remove-token"],
        ["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners"],
        ["api", "-X", "DELETE", _RM],
    ],
)
def test_other_spellings_stay_refused(argv: list[str]) -> None:
    assert request_for_argv(argv) is None, argv
```

Existing tests:

- `tests/test_charlie_work_github_writes.py::test_is_mutating_api_method_spellings_and_preserved_reads` asserts `request_for_argv(["api", "-X", "POST", "repos/o/r/actions/runners/remove-token"]) is None`. With exact matching on the `{owner}/{repo}` placeholder spelling this stays `None` and the test stays green unchanged. Do not edit or delete that line. If you add a sentence to that test's docstring, say that only the placeholder spelling ci_fleet sends has a row.
- `tests/test_charlie_work_github_writes.py::test_token_minting_posts_do_not_retry_post_send_failures` is unchanged and must stay green.

## Out of scope

- The stop-before-mint ordering in `ci_fleet`'s `gracefully_remove_runner`. That code lives in the installed `ci_fleet` package, not in this repository.
- Adding a `try`/`except` around `_run_fleet_autoscale_prologue` or its call site in `fleet_loop`.
- Any other `gh api -X` row, a general POST row, or a redesign of the gh-argv table into a dedicated `ci_fleet` client.
- Option B's config-load refusal, unless the operator chooses Option B.

Background: docs/design/2026-12-11-deepening-gh-argv-edge.md (proposed design, not yet merged).
