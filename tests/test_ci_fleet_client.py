from __future__ import annotations

from pathlib import Path

import pytest

from _fake_transport import FakeAdapter, make_github, ok, send_via_guard, sent
from _fakes_github import FakeGitHub
from charlie_work.github import GitHubError, GitHubRunResult
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.github_transport import RestRequest
from charlie_work.local_no_remote import NO_REMOTE, no_remote_result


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


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(
            ["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/registration-token"],
            id="mint-registration-token",
        ),
        pytest.param(
            ["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners/remove-token"],
            id="mint-remove-token",
        ),
        pytest.param(["api", "-X", "DELETE", "repos/o/r/git/refs/heads/x"], id="-X-DELETE"),
        pytest.param(["api", "-X=DELETE", "repos/o/r/git/refs/heads/x"], id="-X=DELETE"),
        pytest.param(["api", "-XDELETE", "repos/o/r/git/refs/heads/x"], id="-XDELETE"),
        pytest.param(
            ["api", "-X", "POST", "repos/o/r/actions/runners/remove-token"], id="-X-POST"
        ),
        pytest.param(["api", "--method", "PATCH", "repos/o/r/issues/1"], id="--method-PATCH"),
        pytest.param(
            ["api", "--method=PUT", "repos/o/r/branches/main/protection"], id="--method=PUT"
        ),
        pytest.param(["api", "-X"], id="-X-valueless"),
        pytest.param(["api", "--method"], id="--method-valueless"),
        pytest.param(["api", "repos/o/r/issues", "-f", "title=x"], id="-f-separated"),
        pytest.param(["api", "repos/o/r/issues", "--field=labels[]=bug"], id="--field"),
        pytest.param(["api", "repos/o/r/issues", "-ftitle=x"], id="-f-attached"),
        pytest.param(["api", "repos/o/r/issues", "-Flabels[]=bug"], id="-F-attached"),
        pytest.param(["api", "repos/o/r/issues", "-F"], id="-F-valueless"),
        pytest.param(["api", "repos/o/r/issues", "--raw-field", "title=x"], id="--raw-field"),
        pytest.param(["api", "repos/o/r/issues", "--input", "body.json"], id="--input"),
        pytest.param(["api", "repos/o/r/issues", "--input=-"], id="--input=-"),
        pytest.param(["api"], id="api-alone"),
        pytest.param(["api", "--paginate", "repos/o/r/pulls"], id="paginate"),
        pytest.param(["api", "repos/o/r/pulls", "-H", "Accept: x"], id="header"),
        pytest.param(["api", "graphql"], id="graphql"),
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
    with pytest.raises(GitHubError) as edge_excinfo:
        local.ci_fleet_client().run(argv)

    assert str(edge_excinfo.value) == f"{NO_REMOTE} (gh api repos/o/r)"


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
