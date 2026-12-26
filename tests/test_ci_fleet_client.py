"""Tests for the read-only Edge client handed to ci_fleet."""

from __future__ import annotations

from pathlib import Path

import pytest

from _fake_transport import FakeAdapter, make_github, ok, send_via_guard, sent
from _fakes_github import FakeGitHub
from charlie_work.github import GitHubError, GitHubRunResult
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.github_transport import RestRequest
from charlie_work.local_no_remote import no_remote_result


def test_edge_client_serves_a_rest_get_and_parses_json(tmp_path: Path) -> None:
    payload = {"total_count": 1, "runners": [{"id": 7}]}
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(payload)]))

    result = gh.ci_fleet_client().run(
        ["api", "repos/{owner}/{repo}/actions/runners"], json_output=True
    )

    assert result == payload
    assert sent(http) == [("GET", "repos/{owner}/{repo}/actions/runners", None)]


def test_edge_client_keeps_the_query_string(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"runners": []})]))

    gh.ci_fleet_client().run(
        ["api", "repos/o/r/actions/runners?per_page=100&page=1"], json_output=True
    )

    (request,) = http.api_requests
    assert request.route == "repos/o/r/actions/runners"  # type: ignore[union-attr]
    assert request.query == (("per_page", "100"), ("page", "1"))  # type: ignore[union-attr]


def test_edge_client_allow_failure_returns_a_value(tmp_path: Path) -> None:
    gh, _, _ = make_github(
        tmp_path,
        http=FakeAdapter("http", [ok({"message": "Not Found"}, status=404)]),
    )

    result = gh.ci_fleet_client().run(["api", "repos/o/r"], allow_failure=True)

    assert isinstance(result, GitHubRunResult)
    assert result.ok is False


def test_edge_client_matches_the_plain_client_rendering(tmp_path: Path) -> None:
    payload = {"total_count": 0}
    not_found = ok({"message": "Not Found"}, status=404)
    replies = [ok(payload), ok(payload), ok("plain text"), ok("plain text"), not_found, not_found]
    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", replies))
    argv = ["api", "repos/o/r"]

    request = RestRequest.of("GET", "repos/o/r")
    assert send_via_guard(gh, request, json_output=True) == gh.ci_fleet_client().run(
        argv, json_output=True
    )
    assert send_via_guard(gh, request) == gh.ci_fleet_client().run(argv)
    assert send_via_guard(gh, request, allow_failure=True) == gh.ci_fleet_client().run(
        argv, allow_failure=True
    )


# Issue #3809's redundancy report marks these rows coverage-equal because
# CiFleetClient.run rejects them in the same argv-shape guard. The assertions are
# not interchangeable: each row pins one spelling outside the exact accepted
# shape -- a mutation, a body input, an unsupported request feature, a malformed
# or missing endpoint, or non-api argv. Keep every leaf id: removing one fails the
# collect-only gate (#1538) unless the operator applies collect-gate-exempt.
@pytest.mark.parametrize(
    "argv",
    [
        # Unlike --field: the exact registration-token mint, a credential-minting
        # POST that only the provisioning client may accept.
        pytest.param(
            ["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/registration-token"],
            id="mint-registration-token",
        ),
        # Unlike --field: the exact remove-token mint, the second credential-minting
        # POST that only the provisioning client may accept.
        pytest.param(
            ["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/remove-token"],
            id="mint-remove-token",
        ),
        # Unlike --field: a separated short method override makes the request a DELETE.
        pytest.param(["api", "-X", "DELETE", "repos/o/r/git/refs/heads/x"], id="-X-DELETE"),
        # Unlike --field: the equals-attached short method spelling of that DELETE.
        pytest.param(["api", "-X=DELETE", "repos/o/r/git/refs/heads/x"], id="-X=DELETE"),
        # Unlike --field: the concatenated short method spelling of that DELETE.
        pytest.param(["api", "-XDELETE", "repos/o/r/git/refs/heads/x"], id="-XDELETE"),
        # Unlike --field: the token-mint route stays forbidden with concrete owner/repo
        # spelling, not only with the provisioning client's placeholders.
        pytest.param(
            ["api", "-X", "POST", "repos/o/r/actions/runners/remove-token"], id="-X-POST"
        ),
        # Unlike --field: a separated long method override makes the request a PATCH.
        pytest.param(["api", "--method", "PATCH", "repos/o/r/issues/1"], id="--method-PATCH"),
        # Unlike --field: the equals-attached long method spelling of a PUT.
        pytest.param(
            ["api", "--method=PUT", "repos/o/r/branches/main/protection"], id="--method=PUT"
        ),
        # Unlike --field: a valueless short method flag occupies the endpoint position,
        # pinning rejection of an option-like endpoint.
        pytest.param(["api", "-X"], id="-X-valueless"),
        # Unlike --field: a valueless long method flag occupies the endpoint position,
        # pinning rejection of that option spelling too.
        pytest.param(["api", "--method"], id="--method-valueless"),
        # Unlike --field: the separated -f/--raw-field raw-string shorthand makes gh
        # default to POST.
        pytest.param(["api", "repos/o/r/issues", "-f", "title=x"], id="-f-separated"),
        # Kept leaf: the attached long typed-field spelling makes gh default to POST.
        pytest.param(["api", "repos/o/r/issues", "--field=labels[]=bug"], id="--field"),
        # Unlike --field: the concatenated -f/--raw-field raw-string shorthand spelling.
        pytest.param(["api", "repos/o/r/issues", "-ftitle=x"], id="-f-attached"),
        # Unlike --field: the concatenated -F/--field typed-parameter shorthand spelling.
        pytest.param(["api", "repos/o/r/issues", "-Flabels[]=bug"], id="-F-attached"),
        # Unlike --field: a valueless -F/--field typed-parameter shorthand is malformed input that
        # must still be rejected before either transport.
        pytest.param(["api", "repos/o/r/issues", "-F"], id="-F-valueless"),
        # Unlike --field: the separated long raw-field spelling makes gh default to POST.
        pytest.param(["api", "repos/o/r/issues", "--raw-field", "title=x"], id="--raw-field"),
        # Unlike --field: --input reads a request body from a file rather than adding a field.
        pytest.param(["api", "repos/o/r/issues", "--input", "body.json"], id="--input"),
        # Unlike --field: --input=- reads the request body from stdin, another body
        # source that must be rejected before either transport.
        pytest.param(["api", "repos/o/r/issues", "--input=-"], id="--input=-"),
        # Unlike --field: no endpoint is present at all, pinning the missing-PATH side
        # of the exact-shape allowlist.
        pytest.param(["api"], id="api-alone"),
        # Unlike --field: --paginate is read-only but still outside the exact accepted argv.
        pytest.param(["api", "--paginate", "repos/o/r/pulls"], id="paginate"),
        # Unlike --field: a custom header is read-only but still outside the exact argv.
        pytest.param(["api", "repos/o/r/pulls", "-H", "Accept: x"], id="header"),
        pytest.param(["api", "graphql"], id="graphql"),
        # Unlike --field: noun-verb gh argv is outside the api namespace entirely.
        pytest.param(["pr", "view", "1"], id="pr-view"),
    ],
)
def test_edge_client_refuses_every_other_argv(tmp_path: Path, argv: list[str]) -> None:
    gh, http, gh_adapter = make_github(tmp_path)
    client = gh.ci_fleet_client()

    for allow_failure in (False, True):
        with pytest.raises(GitHubError, match="unsupported argv"):
            client.run(argv, allow_failure=allow_failure)

    assert http.api_requests == []
    assert gh_adapter.api_requests == []


def test_local_file_github_edge_client_reproduces_the_no_remote_failure(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")
    argv = ["api", "repos/o/r"]

    assert local.ci_fleet_client().run(argv, allow_failure=True) == no_remote_result()
    with pytest.raises(GitHubError) as local_excinfo:
        local.run(argv)
    with pytest.raises(GitHubError) as edge_excinfo:
        local.ci_fleet_client().run(argv)

    assert str(edge_excinfo.value) == str(local_excinfo.value)


def test_fake_edge_client_answers_empty_and_can_be_scripted() -> None:
    fake = FakeGitHub()
    client = fake.ci_fleet_client()
    argv = ["api", "repos/o/r"]

    assert client.run(argv, json_output=True) == []
    assert client.run(argv) == ""

    fake.ops.answer("ci_fleet_client.run", {"scripted": True})
    assert client.run(argv, json_output=True) == {"scripted": True}
    assert fake.ops.calls_to("ci_fleet_client.run") == [
        ((argv,), {"json_output": True, "allow_failure": False}),
        ((argv,), {"json_output": False, "allow_failure": False}),
        ((argv,), {"json_output": True, "allow_failure": False}),
    ]
