from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work import github as github_module
from charlie_work.config import RuntimeConfig
from charlie_work.github import GitHubError, GitHubNotFoundError
from charlie_work.github_transport import FailureKind, Response, RestRequest
from charlie_work.github_transport.json_read import JsonRead, RunListRead
from charlie_work.github_transport.legacy_argv import request_for_argv

from _fake_transport import FakeAdapter, failure, gh_kill_switch_runtime, make_github, ok

ROW_COUNT = 1


def _runtime(tmp_path: Path, **overrides: object) -> RuntimeConfig:
    return RuntimeConfig(
        state_dir=str(tmp_path / ".var" / "charlie-work"),
        gh_max_retries=0,
        **overrides,  # type: ignore[arg-type]
    )


def test_rest_get_row_translates_to_a_typed_request() -> None:
    translated = request_for_argv(["api", "repos/o/r/pulls?state=open", "--paginate"])
    assert isinstance(translated.request, RestRequest)
    assert translated.request.method == "GET"
    assert translated.paginate is True


def test_job_log_route_translates_with_redirect_following() -> None:
    translated = request_for_argv(["api", "repos/{owner}/{repo}/actions/jobs/9/logs"])
    assert isinstance(translated.request, RestRequest)
    assert translated.request.follow_redirect is True
    plain = request_for_argv(["api", "repos/{owner}/{repo}/pulls/9"])
    assert isinstance(plain.request, RestRequest)
    assert plain.request.follow_redirect is False


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "view", "1", "--web"],
        ["api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=x"],
        ["api", "graphql", "-f", "query=mutation { x }"],
        ["api", "graphql", "-f", "query=query { a }"],
        ["issue", "list", "--json", "number", "--assignee", "me"],
        ["api", "repos/o/r/pulls", "-H", "X-Other: 1"],
        ["run", "list", "--user", "me", "--json", "databaseId"],
        ["run", "cancel", "7"],
        ["run", "rerun", "7"],
        ["run", "rerun", "7", "--failed"],
        [],
        ["auth", "status"],
        ["auth", "token"],
    ],
)
def test_everything_else_is_a_verbatim_passthrough(argv: list[str]) -> None:
    assert request_for_argv(argv) is None


def test_kill_switch_forces_passthrough_even_for_a_translatable_shape(tmp_path: Path) -> None:
    gh_adapter = FakeAdapter("gh", [ok([{"number": 1}])], token="tok-1")
    gh, http, gh_adapter = make_github(tmp_path, gh=gh_adapter, runtime=gh_kill_switch_runtime())
    assert gh.run(["api", "repos/o/r/pulls"], json_output=True) == [{"number": 1}]
    assert http.calls == []
    assert len(gh_adapter.requests) == 1


def test_row_count_ratchet() -> None:
    rows = {type(request_for_argv(argv).request) for argv in (["api", "repos/o/r/pulls"],)}
    assert len(rows) <= ROW_COUNT


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "view", "x", "--json", "state"],
        ["issue", "checks", "1", "--json", "name"],
        ["issue", "list", "--search", "x", "--json", "number"],
        ["issue", "list", "--label", "a", "--label", "b", "--json", "number"],
        ["pr", "list", "--state", "bogus", "--json", "number"],
        ["pr", "list", "--limit", "0", "--json", "number"],
    ],
)
def test_json_rows_fail_closed_to_passthrough(argv: list[str]) -> None:
    assert request_for_argv(argv) is None


def test_json_reads_are_never_mutations() -> None:
    assert JsonRead("pr", "view", "state", number=1).is_mutation is False
    assert RunListRead("databaseId").is_mutation is False


def test_legacy_mutation_classification_is_unchanged() -> None:
    assert request_for_argv(["pr", "merge", "1"]) is None
    assert request_for_argv(["api", "repos/o/r/pulls"]).request.is_mutation is False
    assert request_for_argv(["api", "repos/o/r/issues", "-f", "a=b"]) is None
    assert request_for_argv(["run", "cancel", "7"]) is None


def test_shim_serves_a_rest_get_over_http_and_parses_json(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([{"number": 1}])]))
    assert gh.run(["api", "repos/o/r/pulls"], json_output=True) == [{"number": 1}]
    assert len(http.requests) == 1


def test_shim_routes_passthrough_to_gh_even_in_http_mode(tmp_path: Path) -> None:
    gh_adapter = FakeAdapter(
        "gh", [Response(200, (), "hello\n", "gh", returncode=0)], token="tok-1"
    )
    gh, http, gh_adapter = make_github(tmp_path, gh=gh_adapter)
    result = gh.auth_status()
    assert result.ok is True
    assert result.value == "hello"
    assert http.calls == []
    assert len(gh_adapter.calls) == 1


def test_shim_not_found_raises_the_specific_error(tmp_path: Path) -> None:
    body = '{"message": "Not Found"}'
    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(body, status=404)]))
    with pytest.raises(GitHubNotFoundError):
        gh.run(["api", "repos/o/r/pulls/9"], json_output=True)


def test_shim_allow_failure_returns_a_result_value(tmp_path: Path) -> None:
    gh, _, _ = make_github(
        tmp_path,
        http=FakeAdapter("http", [ok('{"message": "Server Error"}', status=500)]),
        runtime=RuntimeConfig(gh_max_retries=0),
    )
    result = gh.run(["api", "repos/o/r/pulls"], json_output=True, allow_failure=True)
    assert result.ok is False
    assert result.returncode == 1


def test_shim_timeout_maps_to_returncode_124(tmp_path: Path) -> None:
    gh, _, _ = make_github(
        tmp_path,
        http=FakeAdapter("http", [failure(FailureKind.TIMEOUT, "timed out")]),
        runtime=RuntimeConfig(gh_max_retries=0),
    )
    result = gh.run(["api", "repos/o/r/pulls"], allow_failure=True)
    assert result.returncode == 124
    with pytest.raises(GitHubError):
        gh.run(["api", "repos/o/r/pulls"])


def test_shim_dry_run_does_not_suppress_a_dialect_read(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True, http=FakeAdapter("http", [ok({"data": {
        "repository": {"pullRequest": {"state": "OPEN"}}}})]))  # fmt: skip

    assert gh.pr_view(7, fields="state") == {"state": "OPEN"}
    assert len(http.api_requests) == 1


def test_shim_refuses_an_argv_with_no_row(tmp_path: Path) -> None:
    gh, http, gh_adapter = make_github(tmp_path)
    with pytest.raises(GitHubError, match="unsupported argv"):
        gh.run(["pr", "merge", "1"])
    assert http.calls == [] and gh_adapter.calls == []


@pytest.mark.parametrize("kill_switch", [False, True])
def test_shim_multi_label_issue_list_is_refused_on_both_transports(
    tmp_path: Path, kill_switch: bool
) -> None:
    gh_adapter = FakeAdapter("gh", [ok([])], token="tok-1")
    runtime = gh_kill_switch_runtime() if kill_switch else None
    gh, http, gh_adapter = make_github(tmp_path, gh=gh_adapter, runtime=runtime)
    argv = ["issue", "list", "--label", "a", "--label", "b", "--json", "number"]
    with pytest.raises(GitHubError, match="unsupported argv"):
        gh.run(argv, json_output=True)
    assert http.calls == []
    assert gh_adapter.calls == []


@pytest.mark.parametrize("kill_switch", [False, True])
def test_issue_list_capability_refuses_multiple_labels_on_both_transports(
    tmp_path: Path, kill_switch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_ISSUE_LIST_REST", "off")
    gh_adapter = FakeAdapter("gh", [ok([])], token="tok-1")
    runtime = gh_kill_switch_runtime() if kill_switch else None
    gh, http, gh_adapter = make_github(tmp_path, gh=gh_adapter, runtime=runtime)
    with pytest.raises(GitHubError, match="unsupported"):
        gh.issue_list(labels=["a", "b"])
    assert http.calls == []
    assert gh_adapter.calls == []


def test_rest_get_is_candidate():
    translated = request_for_argv(["api", "rate_limit"])
    assert translated is not None
    assert isinstance(translated.request, RestRequest)


def test_graphql_mutation_is_not_candidate():
    assert request_for_argv(["api", "graphql", "-f", "query=mutation { addLabel }"]) is None


_MODELLED_ELSEWHERE = {
    ("api", "repos/{owner}/{repo}/actions/jobs/1/logs"): RestRequest,
}


@pytest.mark.parametrize(
    "args",
    [
        ["api", "repos/{owner}/{repo}/issues/1/labels", "-f", "labels[]=bug"],
        ["api", "repos/{owner}/{repo}/issues/1", "-X", "PATCH"],
        ["api", "repos/{owner}/{repo}/actions/jobs/1/logs"],
        ["issue", "list", "--json", "number"],
        ["pr", "view", "1", "--json", "state"],
        ["pr", "merge", "1", "--squash"],
        ["api", "repos/{owner}/{repo}/issues", "--jq", ".[].number"],
        ["api", "repos/{owner}/{repo}/issues", "--slurp"],
        ["api", "repos/{owner}/{repo}/issues", "-i"],
        ["api", "repos/{owner}/{repo}/issues", "--include"],
        ["api", "repos/{owner}/{repo}/issues", "--template", "x"],
        ["api", "repos/{owner}/{repo}/issues", "-t", "x"],
        ["api", "repos/{owner}/{repo}/issues", "--method", "GET"],
        ["api", "repos/{owner}/{repo}/issues", "--hostname", "example.com"],
        ["api", "repos/{owner}/{repo}/issues", "--cache", "1h"],
        ["api", "repos/{owner}/{repo}/issues", "-p", "1"],
        ["api", "repos/{owner}/{repo}/issues", "--preview", "x"],
        ["api", "-q", ".foo", "repos/{owner}/{repo}/issues"],
        ["api", "repos/{owner}/{repo}/issues", "repos/{owner}/{repo}/pulls"],
        ["api", "graphql", "-f", "query=query { viewer { login } }"],
        ["api", "graphql", "-f", "query=query { x }", "-H", "Accept: application/json"],
        ["api", "graphql", "-f", "query=query { x }", "-f", "unknownfield=bar"],
        ["api", "graphql", "-f", "query=query { x }", "--jq", ".data"],
    ],
)
def test_excluded_shapes_are_not_candidates(args):
    translated = request_for_argv(args)
    modelled = _MODELLED_ELSEWHERE.get(tuple(args))
    if modelled is None:
        assert translated is None
    else:
        assert isinstance(translated.request, modelled)


def test_paginate_before_path_is_candidate():
    translated = request_for_argv(["api", "--paginate", "repos/{owner}/{repo}/pulls"])
    assert translated is not None
    assert translated.paginate is True


def test_build_request_plan_detects_paginate_flag():
    translated = request_for_argv(["api", "repos/{owner}/{repo}/issues", "--paginate"])
    assert translated.paginate is True


def test_build_request_plan_detects_paginate_flag_before_path():
    translated = request_for_argv(["api", "--paginate", "repos/{owner}/{repo}/pulls"])
    assert translated.paginate is True
    assert translated.request.route == "repos/{owner}/{repo}/pulls"


def test_non_candidate_never_touches_http(tmp_path: Path):
    github, http, gh_adapter = make_github(tmp_path, runtime=_runtime(tmp_path))
    with pytest.raises(github_module.GitHubError, match="unsupported argv"):
        github.run(["pr", "merge", "1", "--squash"])
    assert http.calls == [] and gh_adapter.calls == []


def test_is_mutating_classifies_readonly_and_mutating() -> None:
    for mutating in (["pr", "merge", "1"], ["issue", "edit", "1"], ["label", "create", "x"]):
        assert request_for_argv(mutating) is None
    assert request_for_argv(["run", "cancel", "7"]) is None


def test_is_mutating_api_method_spellings_and_preserved_reads() -> None:
    for mutating in (
        ["api", "-X", "DELETE", "repos/o/r/git/refs/heads/x"],
        ["api", "-X=DELETE", "repos/o/r/git/refs/heads/x"],
        ["api", "-XDELETE", "repos/o/r/git/refs/heads/x"],
        ["api", "-X", "POST", "repos/o/r/actions/runners/remove-token"],
        ["api", "--method", "PATCH", "repos/o/r/issues/1"],
        ["api", "--method=PUT", "repos/o/r/branches/main/protection"],
        ["api", "-X"],
        ["api", "--method"],
        ["api", "repos/o/r/issues", "-f", "title=x"],
        ["api", "repos/o/r/issues", "--field=labels[]=bug"],
        ["api", "repos/o/r/issues", "-ftitle=x"],
        ["api", "repos/o/r/issues", "-Flabels[]=bug"],
        ["api", "repos/o/r/issues", "-F"],
        ["api", "repos/o/r/issues", "--raw-field", "title=x"],
        ["api", "repos/o/r/issues", "--input", "body.json"],
        ["api", "repos/o/r/issues", "--input=-"],
    ):
        assert request_for_argv(mutating) is None, mutating

    for readonly in (
        ["api", "rate_limit"],
        ["api", "repos/o/r/commits/abc/check-runs"],
        ["api", "repos/o/r/compare/main...topic"],
        ["api", "repos/o/r/branches/main/protection"],
        ["api", "repos/o/r/pulls/1", "-H", "Accept: application/vnd.github.v3.diff"],
        ["api", "repos/o/r/issues", "--paginate"],
    ):
        translated = request_for_argv(readonly)
        assert translated is not None, readonly
        assert translated.request.is_mutation is False, readonly


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "cancel", "7"],
        ["run", "rerun", "7"],
        ["run", "rerun", "7", "--failed"],
    ],
    ids=["cancel", "rerun", "rerun_failed"],
)
def test_github_run_refuses_the_retired_run_argv(tmp_path: Path, argv: list[str]) -> None:
    github, http, gh_adapter = make_github(tmp_path)

    with pytest.raises(GitHubError, match="unsupported argv"):
        github.run(argv, allow_failure=True)

    assert http.calls == []
    assert gh_adapter.calls == []
