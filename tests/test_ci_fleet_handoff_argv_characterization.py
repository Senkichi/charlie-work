"""Pin the gh argv shapes ci_fleet sends through the client charlie-work hands it.

The reads ci_fleet sends are REST GETs, including its placeholder-spelling
routes. The plain client refuses both runner-token mint POSTs before anything
reaches a transport.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl

import pytest
from ci_fleet.github import GitHubError
from ci_fleet.runners import _mint_registration_token, mint_remove_token

from _fake_transport import FakeAdapter, make_github, ok

_READ_ARGV = [
    ["api", "repos/o/r/actions/runners?per_page=100&page=1"],
    ["api", "repos/o/r/actions/runs?status=queued&per_page=30"],
    ["api", "repos/o/r/actions/runs/7/jobs?per_page=100"],
    ["api", "repos/o/r"],
    ["api", "repos/{owner}/{repo}/actions/runners"],
    ["api", "repos/{owner}/{repo}"],
    ["api", "repos/{owner}/{repo}/actions/runs?branch=main&per_page=100"],
    ["api", "repos/{owner}/{repo}/actions/workflows/ci.yml/runs?per_page=100"],
]


def _handed_client(gh: Any) -> Any:
    # A later unit of this series adds ci_fleet_client() as the only object handed
    # to ci_fleet, so these pins then hold for it unedited.
    return gh.ci_fleet_client() if hasattr(gh, "ci_fleet_client") else gh


def _expected_route_and_query(argv: list[str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    route, _, query_string = argv[1].partition("?")
    route = route.replace("{owner}", "octo").replace("{repo}", "hello")
    return route, tuple(parse_qsl(query_string, keep_blank_values=True))


@pytest.mark.parametrize("argv", _READ_ARGV)
def test_ci_fleet_read_argv_is_sent_as_a_rest_get(tmp_path: Path, argv: list[str]) -> None:
    payload = {"total_count": 0, "runners": []}
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(payload)]))
    client = _handed_client(gh)

    assert client.run(argv, json_output=True) == payload

    assert len(http.api_requests) == 1
    request = http.api_requests[0]
    expected_route, expected_query = _expected_route_and_query(argv)
    assert request.method == "GET"
    assert request.route == expected_route
    assert request.query == expected_query
    assert request.follow_redirect is False


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "Not Found"), (422, "Validation Failed")],
)
def test_ci_fleet_read_failure_raises_githuberror(
    tmp_path: Path, status: int, message: str
) -> None:
    gh, _, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"message": message}, status=status)])
    )
    client = _handed_client(gh)

    with pytest.raises(GitHubError) as excinfo:
        client.run(["api", "repos/o/r"], json_output=True)

    assert f"(HTTP {status})" in str(excinfo.value)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "mint",
    [mint_remove_token, _mint_registration_token],
    ids=["mint_remove_token", "_mint_registration_token"],
)
def test_plain_client_refuses_both_token_mints(
    tmp_path: Path, mint: Callable[[Any], Any], dry_run: bool
) -> None:
    """Pin today's plain client: minting at provisioning goes through
    ``ProvisioningGitHubClient`` (issue 3352), whose own pins live in
    ``tests/test_ci_fleet_provisioning_client.py``.

    The two mints report the refusal differently: ``mint_remove_token``
    returns it as a ``(False, message)`` result, the registration mint raises.
    """
    gh, http, gh_adapter = make_github(tmp_path, dry_run=dry_run)
    client = _handed_client(gh)

    if mint is mint_remove_token:
        minted, message = mint(client)
        assert minted is False
        assert "unsupported argv" in message
    else:
        with pytest.raises(GitHubError, match="unsupported argv"):
            mint(client)

    assert http.calls == []
    assert gh_adapter.calls == []
