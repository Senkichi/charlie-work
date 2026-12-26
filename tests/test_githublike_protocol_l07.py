from __future__ import annotations

import inspect
from pathlib import Path

import pytest

import charlie_work.github as _github_module
from _fake_transport import FakeAdapter, graphql_ok, graphql_variables, make_github, ok, sent
from charlie_work.github import GitHub, _ROUTES
from charlie_work.github_transport.json_read import JsonRead
from charlie_work.github_capabilities import IssuesLike, Lookups

from _githublike_protocol_helpers import _compatible_signature, _lexical_github_defs

ISSUES_MOVED_MEMBERS = (
    "close_issue",
    "issue_view",
    "issue_list",
    "issue_dependencies",
    "are_issues_open",
)


def test_github_isinstance_issueslike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), IssuesLike)


def test_issues_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    for name in ISSUES_MOVED_MEMBERS:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in ISSUES_MOVED_MEMBERS:
        assert hasattr(getattr(GitHub, name), "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )


def test_issues_routes_point_at_the_issues_collaborator() -> None:
    for name in ISSUES_MOVED_MEMBERS:
        assert _ROUTES[name] == "_issues"
    assert _ROUTES["_graphql_issue_dependencies"] == "_transport"
    assert _ROUTES["_graphql_issue_states"] == "_transport"


def test_issues_members_signature_compatible() -> None:
    for name in ISSUES_MOVED_MEMBERS:
        proto_sig = inspect.signature(getattr(IssuesLike, name))
        concrete_sig = inspect.signature(getattr(GitHub, name))
        _compatible_signature(proto_sig, concrete_sig)


def test_close_issue_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"state": "closed"})]))
    result = gh.close_issue(5)

    assert result is True
    assert sent(http) == [("PATCH", "repos/{owner}/{repo}/issues/5", {"state": "closed"})]


def test_close_issue_delegate_returns_false_on_githuberror(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"message": "Validation Failed"}, status=422)])
    )
    assert gh.close_issue(5) is False
    assert sent(http) == [("PATCH", "repos/{owner}/{repo}/issues/5", {"state": "closed"})]


def test_issue_view_delegate_forwards_through_run(tmp_path: Path) -> None:
    reply = graphql_ok({"repository": {"issueOrPullRequest": {"number": 7, "state": "OPEN"}}})
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    result = gh.issue_view(7)

    assert result["number"] == 7
    assert result["state"] == "OPEN"
    (request,) = http.api_requests
    assert graphql_variables(request) == {"owner": "octo", "name": "hello", "number": 7}


def test_issue_list_delegate_forwards_through_list_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.github_capabilities import ISSUE_LIST_FIELDS, _LIST_LIMIT

    calls: list[tuple[JsonRead, str]] = []

    def fake_list_json(self: GitHub, read: JsonRead, *, kind: str) -> list[dict[str, str]]:
        calls.append((read, kind))
        return [{"number": "1"}]

    monkeypatch.setattr(GitHub, "_list_json", fake_list_json)

    gh = GitHub(tmp_path)
    result = gh.issue_list()

    assert result == [{"number": "1"}]
    assert calls == [
        (
            JsonRead(
                "issue",
                "list",
                ISSUE_LIST_FIELDS,
                state="open",
                labels=(),
                limit=_LIST_LIMIT,
                long_call=True,
            ),
            "issues (labels=all, state=open)",
        ),
    ]


def test_issue_list_delegate_uses_owner_shared_list_cache(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    assert gh._issues._list_cache is gh._list_cache

    cache_key = ("issue_list", "open", ())
    gh._list_cache[cache_key] = [{"number": "cached"}]

    result = gh.issue_list()

    assert result == [{"number": "cached"}]
    assert gh._issues.__dict__.get("_list_cache") is None


def test_issue_dependencies_delegate_forwards_through_graphql(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[list[int]] = []

    def fake_graphql_deps(self: GitHub, issue_numbers: list[int]) -> dict[int, list[int]]:
        seen.append(issue_numbers)
        return {1: [2, 3], 4: []}

    monkeypatch.setattr(GitHub, "_graphql_issue_dependencies", fake_graphql_deps)

    gh = GitHub(tmp_path)
    result = gh.issue_dependencies([1, 4])

    assert result == {1: [2, 3], 4: []}
    assert seen == [[1, 4]]


def test_issue_dependencies_fallback_runs_relocated_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_graphql_deps(self: GitHub, issue_numbers: list[int]) -> dict[int, list[int]]:
        raise _github_module.GitHubError("batched query failed")

    monkeypatch.setattr(GitHub, "_graphql_issue_dependencies", fake_graphql_deps)
    blocked_by_calls: list[int] = []
    real_issue_blocked_by = Lookups.issue_blocked_by

    def spy_issue_blocked_by(self: Lookups, issue_number: int):
        blocked_by_calls.append(issue_number)
        return real_issue_blocked_by(self, issue_number)

    monkeypatch.setattr(Lookups, "issue_blocked_by", spy_issue_blocked_by)

    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([{"number": 2}])]))
    result = gh.issue_dependencies([9])

    assert result == {9: [2]}
    assert blocked_by_calls == [9]
    assert sent(http) == [
        ("GET", "repos/{owner}/{repo}/issues/9/dependencies/blocked_by", None),
    ]


def test_are_issues_open_happy_path_through_graphql(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_states(self: GitHub, issue_numbers: list[int]) -> dict[int, bool]:
        return {1: True, 2: False, 3: True}

    monkeypatch.setattr(GitHub, "_graphql_issue_states", fake_states)

    gh = GitHub(tmp_path)
    assert gh.are_issues_open([1, 2, 3]) == {1, 3}


def test_are_issues_open_fallback_closure_runs_through_collaborator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_states(self: GitHub, issue_numbers: list[int]) -> dict[int, bool]:
        raise _github_module.GitHubError("batched state query failed")

    def view(request):
        number = graphql_variables(request)["number"]
        state = "OPEN" if number in (1, 2) else "CLOSED"
        return graphql_ok(
            {"repository": {"issueOrPullRequest": {"number": number, "state": state}}}
        )

    monkeypatch.setattr(GitHub, "_graphql_issue_states", fake_states)
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=view))

    result = gh.are_issues_open([1, 2, 99])

    assert result == {1, 2}
    assert gh._list_cache[("issue_open", 1)] is True
    assert gh._list_cache[("issue_open", 99)] is False
