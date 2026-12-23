from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from _src_ast import parsed

import charlie_work.github as _github_module
from _fake_transport import (
    FakeAdapter,
    FakeTransport,
    graphql_failure,
    graphql_ok,
    graphql_variables,
    make_github,
    ok,
    sent,
)
from charlie_work.github import GitHub, _ROUTES
from charlie_work.github_capabilities import PullRequestsLike
from charlie_work.github_transport.json_read import JsonRead
from charlie_work.github_capabilities.pull_requests import PullRequests

from _githublike_protocol_helpers import _lexical_github_defs

PULL_REQUESTS_MOVED_MEMBERS = (
    "pr_create",
    "pr_list",
    "merged_pr_list",
    "pr_view",
    "pr_diff",
    "pr_commits",
    "pr_ready",
    "merged_prs_for_issue",
)


def test_github_isinstance_pullrequestslike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), PullRequestsLike)


def test_pullrequests_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    for name in PULL_REQUESTS_MOVED_MEMBERS:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in PULL_REQUESTS_MOVED_MEMBERS:
        delegate = getattr(GitHub, name)
        assert hasattr(delegate, "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )
        assert delegate.__wrapped__ is vars(PullRequests)[name], (
            f"GitHub.{name}.__wrapped__ does not point at PullRequests.{name}"
        )


def test_pullrequests_routes_point_at_the_pull_requests_collaborator() -> None:
    for name in PULL_REQUESTS_MOVED_MEMBERS:
        assert _ROUTES[name] == "_pull_requests"


def test_pr_create_delegate_forwards_through_run(tmp_path: Path) -> None:
    reply = ok({"number": 42, "html_url": "https://github.com/OWNER/REPO/pull/42"}, status=201)
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))
    result = gh.pr_create("feature-branch", "main", "My title", "My body")

    assert result == 42
    assert sent(http) == [
        (
            "POST",
            "repos/{owner}/{repo}/pulls",
            {"head": "feature-branch", "base": "main", "title": "My title", "body": "My body"},
        )
    ]


def test_pr_create_delegate_returns_zero_on_dry_run(tmp_path: Path) -> None:
    gh = GitHub(tmp_path, dry_run=True)
    result = gh.pr_create("feature-branch", "main", "title", "body")
    assert result == 0


def test_pr_list_delegate_forwards_through_list_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.github_capabilities import PR_LIST_FIELDS, _LIST_LIMIT

    calls: list[tuple[JsonRead, str]] = []

    def fake_list_json(self: GitHub, read: JsonRead, *, kind: str) -> list[dict[str, str]]:
        calls.append((read, kind))
        return [{"number": "1"}]

    monkeypatch.setattr(GitHub, "_list_json", fake_list_json)

    gh = GitHub(tmp_path)
    result = gh.pr_list()

    assert result == [{"number": "1"}]
    assert calls == [
        (
            JsonRead(
                "pr", "list", PR_LIST_FIELDS, state="open", limit=_LIST_LIMIT, long_call=True
            ),
            "open PRs",
        ),
    ]


def test_pr_list_delegate_uses_owner_shared_list_cache(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache[("pr_list",)] = [{"number": "cached"}]

    result = gh.pr_list()

    assert result == [{"number": "cached"}]
    assert gh._pull_requests.__dict__.get("_list_cache") is None


def test_merged_pr_list_delegate_forwards_through_run(tmp_path: Path) -> None:
    def pr(number: int, merged_at: str | None) -> dict:
        return {
            "number": number,
            "title": "t",
            "body": "",
            "merged_at": merged_at,
            "head": {"ref": f"b{number}", "sha": "s", "repo": {"full_name": "o/r"}},
            "base": {"repo": {"full_name": "o/r"}},
        }

    page = [pr(1, "2026-01-01T00:00:00Z"), pr(2, None)]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(page), ok([])]))
    result = gh.merged_pr_list()

    assert [item["number"] for item in result] == [1]
    assert sent(http)[0] == ("GET", "repos/{owner}/{repo}/pulls", None)
    assert dict(http.api_requests[0].query) == {  # type: ignore[union-attr]
        "state": "closed",
        "sort": "updated",
        "direction": "desc",
        "per_page": "100",
        "page": "1",
    }


def test_merged_pr_list_delegate_raises_githuberror_on_bad_shape(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"unexpected": "shape"})]))
    with pytest.raises(_github_module.GitHubError, match="no parseable list for page 1"):
        gh.merged_pr_list()
    assert len(http.api_requests) == 1


def test_pr_view_delegate_forwards_through_run(tmp_path: Path) -> None:
    node = {"number": 7, "title": "t"}
    reply = graphql_ok({"repository": {"pullRequest": node}})
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    result = gh.pr_view(7)

    assert result["number"] == 7
    assert result["title"] == "t"
    (request,) = http.api_requests
    assert graphql_variables(request) == {"owner": "octo", "name": "hello", "number": 7}


def test_pr_diff_delegate_forwards_through_run(tmp_path: Path) -> None:
    diff_text = "diff --git a/x b/x\n+added line\n"
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(diff_text)]))
    result = gh.pr_diff(9)

    assert result == diff_text.strip()
    assert sent(http) == [("GET", "repos/{owner}/{repo}/pulls/9", None)]
    assert http.api_requests[0].accept == "application/vnd.github.v3.diff"  # type: ignore[union-attr]


def test_pr_commits_delegate_forwards_through_run(tmp_path: Path) -> None:
    commits = [{"commit": {"message": "subject\n\nbody"}}]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(commits)]))
    result = gh.pr_commits(11)

    assert result == commits
    assert sent(http) == [("GET", "repos/{owner}/{repo}/pulls/11/commits", None)]
    assert dict(http.api_requests[0].query) == {"per_page": "100"}  # type: ignore[union-attr]


def test_pr_ready_delegate_forwards_through_run(tmp_path: Path) -> None:
    replies = [
        graphql_ok({"repository": {"pullRequest": {"id": "PR_node13"}}}),
        graphql_ok({"markPullRequestReadyForReview": {"pullRequest": {"number": 13}}}),
    ]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", replies))

    result = gh.pr_ready(13)

    assert isinstance(result, _github_module.GitHubRunResult)
    assert result.ok is True
    read, mutation = http.api_requests
    assert graphql_variables(read) == {"owner": "octo", "name": "hello", "number": 13}
    assert "markPullRequestReadyForReview" in mutation.document
    assert graphql_variables(mutation) == {"id": "PR_node13"}


def test_pr_ready_delegate_returns_synthetic_result_on_dry_run(tmp_path: Path) -> None:
    reply = graphql_ok({"repository": {"pullRequest": {"id": "PR_node13"}}})
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]), dry_run=True)

    result = gh.pr_ready(13)

    assert isinstance(result, _github_module.GitHubRunResult)
    assert result.ok is True
    assert len(http.api_requests) == 1


def test_l06b_reexports_have_cold_import_identity() -> None:
    import charlie_work.issue_linking as _issue_linking_module
    from charlie_work.github_capabilities import pull_requests as _pull_requests_module

    assert _github_module._CLOSING_KEYWORDS_ALT is _issue_linking_module._CLOSING_KEYWORDS_ALT
    assert _github_module.MergedPRSearchResult is _pull_requests_module.MergedPRSearchResult
    assert _github_module._MergedPRSearchResult is _pull_requests_module.MergedPRSearchResult
    assert _github_module.MERGED_PR_LIST_FIELDS is _pull_requests_module.MERGED_PR_LIST_FIELDS


def test_l06b_repointed_names_no_longer_exposed_by_github() -> None:
    assert not hasattr(_github_module, "linked_issue_number")
    assert not hasattr(_github_module, "iter_unnegated_closing_keyword_matches")
    assert not hasattr(_github_module, "_CLOSING_KEYWORD_REF")


def test_merged_prs_for_issue_behavior_through_fake_owner() -> None:
    nodes = [
        {
            "number": 10,
            "title": "Fixes #42",
            "body": "",
            "headRefName": "worker-branch-no-issue-pattern",
            "isCrossRepository": False,
            "state": "MERGED",
            "headRefOid": "abc123",
        },
        {
            "number": 11,
            "title": "unrelated change",
            "body": "",
            "headRefName": "agent/issue-7-something",
            "isCrossRepository": False,
            "state": "MERGED",
            "headRefOid": "def456",
        },
    ]
    transport = FakeTransport(lambda request: graphql_ok({"search": {"nodes": nodes}}))

    class _FakeOwner:
        _transport_v2 = transport

        def _repo_owner_name(self) -> tuple[str, str]:
            return ("octo", "hello")

    pull_requests = PullRequests(_FakeOwner())
    result = pull_requests.merged_prs_for_issue(42, branch_prefix="agent/issue")

    assert isinstance(result, _github_module.MergedPRSearchResult)
    assert result.ok is True
    assert [pr["number"] for pr in result] == [10]
    (request,) = transport.requests
    assert graphql_variables(request) == {
        "q": 'repo:octo/hello is:pr is:merged "#42"',
        "first": 20,
    }


def test_merged_prs_for_issue_returns_not_ok_on_search_failure_through_fake_owner() -> None:
    transport = FakeTransport(lambda request: graphql_failure("rate limited", "RATE_LIMITED"))

    class _FakeOwner:
        _transport_v2 = transport

        def _repo_owner_name(self) -> tuple[str, str]:
            return ("octo", "hello")

    pull_requests = PullRequests(_FakeOwner())
    result = pull_requests.merged_prs_for_issue(42, branch_prefix="agent/issue")

    assert isinstance(result, _github_module.MergedPRSearchResult)
    assert result.ok is False
    assert list(result) == []


def test_issue_linking_imports_without_charlie_work_github() -> None:
    script = (
        "import sys\n"
        "import charlie_work.issue_linking\n"
        "assert 'charlie_work.github' not in sys.modules, sorted(sys.modules)\n"
        "assert 'charlie_work.github_capabilities' not in sys.modules, sorted(sys.modules)\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


def test_github_direct_def_count_is_two() -> None:
    import ast

    tree = parsed(Path(_github_module.__file__))
    (github_cls,) = [
        n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "GitHub"
    ]
    all_defs = {
        child.name
        for child in github_cls.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert all_defs == {"__post_init__", "run", "ci_fleet_client"}, all_defs
