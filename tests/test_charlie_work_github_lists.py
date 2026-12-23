from __future__ import annotations

import logging
from pathlib import Path
import pytest
from _fake_transport import (
    FakeAdapter,
    graphql_failure,
    graphql_ok,
    graphql_variables,
    make_github,
    ok,
    paged_connection,
    sent,
)
from charlie_work import github as github_module
from charlie_work.config import RuntimeConfig


def test_github_merged_pr_list_uses_rest_pagination(tmp_path: Path) -> None:
    gh, http, gh_adapter = make_github(tmp_path, http=FakeAdapter("http", [ok([])]))
    gh.merged_pr_list()

    assert sent(http) == [("GET", "repos/{owner}/{repo}/pulls", None)]
    assert dict(http.api_requests[0].query)["state"] == "closed"  # type: ignore[union-attr]
    assert gh_adapter.api_requests == []


def test_github_merged_pr_list_retries_on_transient_gateway_error(
    monkeypatch, tmp_path: Path
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: sleeps.append(seconds))
    http = FakeAdapter("http", [ok("Bad Gateway", status=502), ok([])])
    gh, http, _ = make_github(tmp_path, http=http)

    result = gh.merged_pr_list()

    assert result == []
    assert len(http.api_requests) == 2
    assert len(sleeps) == 1


def test_github_merged_pr_list_gives_up_after_max_retries(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)
    http = FakeAdapter("http", [ok("Bad Gateway", status=502)])
    gh, http, _ = make_github(tmp_path, http=http, runtime=RuntimeConfig(gh_max_retries=2))

    with pytest.raises(github_module.GitHubError):
        gh.merged_pr_list()

    assert len(http.api_requests) == 3


def test_github_merged_pr_list_does_not_retry_non_transient_error(
    monkeypatch, tmp_path: Path
) -> None:
    http = FakeAdapter("http", [ok({"message": "Bad credentials"}, status=401)])
    gh, http, _ = make_github(tmp_path, http=http)

    with pytest.raises(github_module.GitHubError):
        gh.merged_pr_list()

    assert [(r.method, r.route) for r in http.api_requests] == [  # type: ignore[union-attr]
        ("GET", "repos/octo/hello/pulls")
    ] * 2


def test_issue_list_raises_limit_to_500_and_warns_on_truncation(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_ISSUE_LIST_REST", "off")
    caplog.set_level(logging.WARNING)
    limit = github_module._LIST_LIMIT
    adapter = FakeAdapter("http", handler=paged_connection("issues", limit + 100))
    gh, http, _ = make_github(tmp_path, http=adapter)

    result = gh.issue_list("automated-ready")

    assert len(result) == limit
    assert len(http.api_requests) == limit // 100
    assert any("truncated" in record.message for record in caplog.records)


def test_pr_list_raises_limit_to_500_and_warns_on_truncation(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.WARNING)
    limit = github_module._LIST_LIMIT
    adapter = FakeAdapter("http", handler=paged_connection("pullRequests", limit + 100))
    gh, http, _ = make_github(tmp_path, http=adapter)

    result = gh.pr_list()

    assert len(result) == limit
    assert len(http.api_requests) == limit // 100
    assert any("truncated" in record.message for record in caplog.records)


def test_branch_protection_caches_per_pass(tmp_path: Path) -> None:
    http = FakeAdapter("http", [ok({"required_status_checks": {"strict": True}})])
    gh, http, _ = make_github(tmp_path, http=http)

    results = [gh.branch_protection("main") for _ in range(5)]
    assert all(r == {"required_status_checks": {"strict": True}} for r in results)
    assert len(http.calls) == 1
    assert sent(http) == [("GET", "repos/{owner}/{repo}/branches/main/protection", None)]

    gh.branch_protection("develop")
    assert len(http.calls) == 2
    gh.branch_protection("develop")
    assert len(http.calls) == 2

    gh.invalidate_list_cache()
    gh._list_cache[("_repo_owner_name",)] = ("octo", "hello")
    gh.branch_protection("main")
    assert len(http.calls) == 3


def test_branch_protection_caches_failed_read_too(monkeypatch, tmp_path: Path) -> None:
    http = FakeAdapter("http", [ok({"message": "Not Found"}, status=404)])
    gh, http, _ = make_github(tmp_path, http=http)

    assert gh.branch_protection("main") is None
    assert gh.branch_protection("main") is None
    assert gh.branch_protection("main") is None
    assert sent(http) == [("GET", "repos/{owner}/{repo}/branches/main/protection", None)]


def test_github_are_issues_open_normalizes_uppercase_state(tmp_path: Path) -> None:
    from charlie_work.github import GitHub as RealGitHub
    from charlie_work.github import GitHubError

    states = {100: "OPEN", 200: "CLOSED", 300: "OPEN", 400: "open"}

    def _fail_graphql(self, numbers):
        raise GitHubError("forced batched-state failure -> per-issue fallback")

    def view(request):
        number = graphql_variables(request)["number"]
        return graphql_ok(
            {"repository": {"issueOrPullRequest": {"number": number, "state": states[number]}}}
        )

    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=view))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RealGitHub, "_graphql_issue_states", _fail_graphql)
        result = gh.are_issues_open([100, 200, 300, 400])

    assert result == {100, 300, 400}, f"Expected {{100, 300, 400}}, got {result}"


def test_are_issues_open_caches_per_pass_and_dedupes_shared_numbers(tmp_path: Path) -> None:
    calls: list[int] = []

    def handler(request):
        if "$number" not in request.document:
            return graphql_failure("batched state query unavailable", "INTERNAL")
        number = graphql_variables(request)["number"]
        calls.append(number)
        state = "OPEN" if number != 200 else "CLOSED"
        return graphql_ok(
            {"repository": {"issueOrPullRequest": {"number": number, "state": state}}}
        )

    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))

    first = gh.are_issues_open([100, 200])
    second = gh.are_issues_open([100, 200, 300])

    assert first == {100}
    assert second == {100, 300}
    assert sorted(calls) == [100, 200, 300]

    gh.invalidate_list_cache()
    gh._list_cache[("_repo_owner_name",)] = ("octo", "hello")
    gh.are_issues_open([100])
    assert calls.count(100) == 2
