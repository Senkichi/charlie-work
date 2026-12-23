from __future__ import annotations

import json
from pathlib import Path

import pytest

from _fake_transport import FakeAdapter, graphql_ok, graphql_variables, make_github, ok
from charlie_work import github as github_module
from _github_fixtures import _read_fixture


def search_reply(nodes: list) -> object:
    return graphql_ok({"search": {"nodes": nodes}})


def test_merged_pr_list_uses_rest_pagination_and_filters_merged(tmp_path: Path) -> None:
    page1 = [
        {
            "number": 1,
            "title": "x",
            "body": "",
            "head": {
                "ref": "agent/issue-1-x",
                "sha": "aaaa1111",
                "repo": {"full_name": "owner/repo"},
            },
            "base": {"repo": {"full_name": "owner/repo"}},
            "merged_at": "2026-07-21T20:00:00Z",
            "state": "closed",
        },
        {
            "number": 2,
            "title": "closed not merged",
            "body": "",
            "head": {"ref": "other", "repo": {"full_name": "owner/repo"}},
            "base": {"repo": {"full_name": "owner/repo"}},
            "merged_at": None,
            "state": "closed",
        },
    ]
    gh, http, gh_adapter = make_github(tmp_path, http=FakeAdapter("http", [ok(page1), ok([])]))

    result = gh.merged_pr_list()

    assert result == [
        {
            "number": 1,
            "title": "x",
            "body": "",
            "headRefName": "agent/issue-1-x",
            "isCrossRepository": False,
            "state": "MERGED",
            "headRefOid": "aaaa1111",
            "mergeCommitOid": None,
            "mergedAt": "2026-07-21T20:00:00Z",
        }
    ]
    assert len(http.api_requests) >= 1
    assert all(
        r.route == "repos/octo/hello/pulls" and dict(r.query)["state"] == "closed"  # type: ignore[union-attr]
        for r in http.api_requests
    )
    assert gh_adapter.api_requests == []


def test_merged_pr_list_raises_on_rest_pagination_error(tmp_path: Path) -> None:
    merged_pr = {
        "number": 1,
        "title": "x",
        "body": "",
        "head": {"ref": "agent/issue-1-x", "repo": {"full_name": "owner/repo"}},
        "base": {"repo": {"full_name": "owner/repo"}},
        "merged_at": "2026-07-21T20:00:00Z",
        "state": "closed",
    }
    replies = [ok([merged_pr]), ok({"message": "Not Found"}, status=404)]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", replies))

    with pytest.raises(github_module.GitHubError):
        gh.merged_pr_list()

    assert len(http.api_requests) == 2


def test_merged_pr_list_raises_on_empty_stdout_not_silent_empty(
    monkeypatch, tmp_path: Path
) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok("")]))
    with pytest.raises(github_module.GitHubError):
        gh.merged_pr_list()

    assert len(http.api_requests) == 1


def test_merged_pr_list_empty_page_terminates_cleanly(tmp_path: Path) -> None:
    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([])]))

    assert gh.merged_pr_list() == []


def test_merged_prs_for_issue_returns_bound_pr_without_graphql_budget_check(
    tmp_path: Path,
) -> None:
    nodes = json.loads(_read_fixture("gh_pr_list_search_merged.json"))
    http = FakeAdapter("http", [search_reply(nodes)])
    gh, http, _ = make_github(tmp_path, http=http)

    result = gh.merged_prs_for_issue(326, branch_prefix="agent/issue")

    assert len(result) == 1
    assert result[0]["number"] == 335
    assert result[0]["state"] == "MERGED"
    (request,) = http.api_requests
    assert graphql_variables(request) == {
        "q": 'repo:octo/hello is:pr is:merged "#326"',
        "first": 20,
    }


def test_merged_prs_for_issue_returns_empty_when_pr_is_not_bound(tmp_path: Path) -> None:
    prs = [
        {
            "number": 1,
            "title": "chore: unrelated",
            "body": "While in the area, this also happens to fix issue #326.",
            "headRefName": "unrelated-cleanup",
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [search_reply(prs)]))

    result = gh.merged_prs_for_issue(326, branch_prefix="agent/issue")

    assert result == []


def test_merged_prs_for_issue_returns_empty_on_gh_failure(tmp_path: Path) -> None:
    gh, _http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"message": "Bad gateway"}, status=502)])
    )

    result = gh.merged_prs_for_issue(326, branch_prefix="agent/issue")

    assert result == []
    assert result.ok is False


def test_normalize_rest_pr_satisfies_merged_pr_list_field_contract() -> None:
    expected: set[str] = set(github_module.MERGED_PR_LIST_FIELDS.split(",")) | set(
        github_module.MERGED_PR_REST_ONLY_FIELDS
    )

    gh = github_module.GitHub(Path("."))
    normalized = gh._normalize_rest_pr(
        {
            "number": 501,
            "title": "fix: something",
            "body": "Closes #494",
            "merged_at": "2026-07-20T20:19:07Z",
            "head": {
                "ref": "agent/issue-494-fix-something",
                "sha": "27a20fbdc0ffee0123456789abcdef0123456789",
                "repo": {"full_name": "Senkichi/charlie-work"},
            },
            "base": {"repo": {"full_name": "Senkichi/charlie-work"}},
        }
    )

    assert set(normalized) == expected, (
        "REST normalizer drifted from MERGED_PR_LIST_FIELDS: "
        f"missing={sorted(expected - set(normalized))} "
        f"extra={sorted(set(normalized) - expected)}"
    )


def test_normalize_rest_pr_maps_head_sha_to_head_ref_oid() -> None:
    gh = github_module.GitHub(Path("."))

    normalized = gh._normalize_rest_pr(
        {
            "number": 1,
            "head": {"ref": "topic", "sha": "deadbeef", "repo": {"full_name": "o/r"}},
            "base": {"repo": {"full_name": "o/r"}},
        }
    )

    assert normalized["headRefOid"] == "deadbeef"


def test_normalize_rest_pr_maps_merge_commit_sha_to_merge_commit_oid() -> None:
    gh = github_module.GitHub(Path("."))

    normalized = gh._normalize_rest_pr(
        {
            "number": 1,
            "head": {"ref": "topic", "sha": "deadbeef", "repo": {"full_name": "o/r"}},
            "base": {"repo": {"full_name": "o/r"}},
            "merge_commit_sha": "c0ffee",
        }
    )

    assert normalized["mergeCommitOid"] == "c0ffee"


def test_normalize_rest_pr_merge_commit_oid_is_none_when_absent() -> None:
    gh = github_module.GitHub(Path("."))

    normalized = gh._normalize_rest_pr(
        {
            "number": 1,
            "head": {"ref": "topic", "sha": "deadbeef", "repo": {"full_name": "o/r"}},
            "base": {"repo": {"full_name": "o/r"}},
        }
    )

    assert normalized["mergeCommitOid"] is None


def test_merged_pr_list_exposes_head_ref_oid_end_to_end(tmp_path: Path) -> None:
    page = [
        {
            "number": 501,
            "title": "fix: something",
            "body": "",
            "merged_at": "2026-07-20T20:19:07Z",
            "head": {"ref": "agent/issue-494", "sha": "27a20fbd", "repo": {"full_name": "o/r"}},
            "base": {"repo": {"full_name": "o/r"}},
        }
    ]
    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(page), ok([])]))

    merged = gh.merged_pr_list()

    assert len(merged) == 1
    assert merged[0]["headRefOid"] == "27a20fbd"
