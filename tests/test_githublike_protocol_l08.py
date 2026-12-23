from __future__ import annotations

import inspect
from pathlib import Path


from charlie_work.github import GitHub, GitHubLike, _ROUTES
from charlie_work.github_capabilities import MergeBranchLike
from charlie_work.github_capabilities._base import GitHubRunResult

from _githublike_protocol_helpers import _compatible_signature, _lexical_github_defs
from _fake_transport import (
    FakeAdapter,
    graphql_ok,
    graphql_variables,
    make_github,
    merge_adapter,
    ok,
    rest_sent,
    sent,
)

MERGE_BRANCH_MOVED_MEMBERS = (
    "merge_pr",
    "delete_branch",
    "pr_update_branch",
    "pr_close",
    "pr_reopen",
    "push_empty_commit",
    "branch_protection",
)

DICT_ASSERTED_MEMBERS = ("branch_protection", "pr_close", "pr_reopen", "push_empty_commit")


def test_github_isinstance_mergebranchlike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), MergeBranchLike)


def test_mergebranch_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    for name in MERGE_BRANCH_MOVED_MEMBERS:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in MERGE_BRANCH_MOVED_MEMBERS:
        assert hasattr(getattr(GitHub, name), "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )


def test_mergebranch_routes_point_at_the_merge_branch_collaborator() -> None:
    for name in MERGE_BRANCH_MOVED_MEMBERS:
        assert _ROUTES[name] == "_merge_branch"


def test_mergebranch_members_signature_compatible() -> None:
    for name in MERGE_BRANCH_MOVED_MEMBERS:
        proto_sig = inspect.signature(getattr(MergeBranchLike, name))
        concrete_sig = inspect.signature(getattr(GitHub, name))
        _compatible_signature(proto_sig, concrete_sig)


def test_githublike_dict_still_has_the_four_redeclared_members() -> None:
    for name in DICT_ASSERTED_MEMBERS:
        assert name in GitHubLike.__dict__, f"GitHubLike is missing {name} from its own __dict__"


def test_branch_protection_delegate_uses_owner_shared_list_cache(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    assert gh._merge_branch._list_cache is gh._list_cache
    assert gh._merge_branch.__dict__.get("_list_cache") is None


def test_merge_pr_delegate_forwards_through_run(tmp_path: Path) -> None:
    reply = ok({"merged": True, "message": "Pull Request successfully merged"})
    gh, http, _ = make_github(tmp_path, http=merge_adapter(reply))
    result = gh.merge_pr(42, "squash")

    assert result == "Pull Request successfully merged"
    assert rest_sent(http) == [
        ("PUT", "repos/{owner}/{repo}/pulls/42/merge", {"merge_method": "squash"})
    ]


def test_merge_pr_delegate_admin_flag_and_merge_flags_precedence(tmp_path: Path) -> None:
    replies = [
        graphql_ok({"repository": {"pullRequest": {"id": "PR_node42"}}}),
        graphql_ok({"enablePullRequestAutoMerge": {"pullRequest": {"number": 42}}}),
    ]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", replies))

    result = gh.merge_pr(42, "rebase", admin=True, merge_flags=("--auto",))

    assert result == "merged #42"
    _read, mutation = http.api_requests
    assert graphql_variables(mutation) == {"id": "PR_node42", "method": "REBASE"}
    assert "enablePullRequestAutoMerge" in mutation.document


def test_delete_branch_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok("", status=204)]))
    result = gh.delete_branch("agent/issue-1-slug")

    assert result is True
    assert sent(http) == [
        ("DELETE", "repos/{owner}/{repo}/git/refs/heads/agent/issue-1-slug", None)
    ]


def test_delete_branch_delegate_returns_false_on_githuberror(tmp_path: Path) -> None:
    reply = ok({"message": "Reference does not exist"}, status=422)
    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))
    assert gh.delete_branch("agent/issue-1-slug") is False


def test_pr_update_branch_delegate_forwards_through_run(tmp_path: Path) -> None:
    reply = ok({"message": "Updating"}, status=202)
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))
    result = gh.pr_update_branch(456)

    assert result is True
    assert sent(http) == [("PUT", "repos/{owner}/{repo}/pulls/456/update-branch", None)]


def test_pr_update_branch_delegate_returns_false_on_githuberror(tmp_path: Path) -> None:
    reply = ok({"message": "conflict"}, status=422)
    gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))
    assert gh.pr_update_branch(456) is False


def test_pr_close_delegate_dry_run_returns_synthetic_ok(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True)
    result = gh.pr_close(7)

    assert isinstance(result, GitHubRunResult)
    assert result.ok is True
    assert http.calls == []


def test_pr_close_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"state": "closed"})]))
    result = gh.pr_close(7)

    assert isinstance(result, GitHubRunResult)
    assert result.ok is True
    assert sent(http) == [("PATCH", "repos/{owner}/{repo}/pulls/7", {"state": "closed"})]


def test_pr_reopen_delegate_dry_run_returns_synthetic_ok(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True)
    result = gh.pr_reopen(7)

    assert isinstance(result, GitHubRunResult)
    assert result.ok is True
    assert http.calls == []


def test_pr_reopen_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"state": "open"})]))
    result = gh.pr_reopen(7)

    assert isinstance(result, GitHubRunResult)
    assert result.ok is True
    assert sent(http) == [("PATCH", "repos/{owner}/{repo}/pulls/7", {"state": "open"})]


def test_push_empty_commit_delegate_dry_run_returns_synthetic_ok_without_calling_run(
    tmp_path: Path,
) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True)
    result = gh.push_empty_commit("agent/issue-1-slug")

    assert isinstance(result, GitHubRunResult)
    assert result.ok is True
    assert http.calls == []


def test_push_empty_commit_delegate_forwards_the_full_four_step_sequence(tmp_path: Path) -> None:
    replies = [
        ok({"object": {"sha": "tip-sha"}}),
        ok({"tree": {"sha": "tree-sha"}}),
        ok({"sha": "new-sha"}),
        ok({"sha": "new-sha"}),
    ]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", replies))
    result = gh.push_empty_commit("agent/issue-1-slug")

    assert result.ok is True
    assert result.value == {"sha": "new-sha"}
    calls = sent(http)
    assert len(calls) == 4
    assert calls[0] == ("GET", "repos/{owner}/{repo}/git/refs/heads/agent/issue-1-slug", None)
    assert calls[1] == ("GET", "repos/{owner}/{repo}/git/commits/tip-sha", None)
    assert calls[2][:2] == ("POST", "repos/{owner}/{repo}/git/commits")
    assert calls[2][2]["tree"] == "tree-sha"  # type: ignore[index]
    assert calls[2][2]["parents"] == ["tip-sha"]  # type: ignore[index]
    assert calls[3] == (
        "PATCH",
        "repos/{owner}/{repo}/git/refs/heads/agent/issue-1-slug",
        {"sha": "new-sha"},
    )


def test_branch_protection_delegate_forwards_through_run_and_caches(tmp_path: Path) -> None:
    reply = ok({"required_status_checks": {"strict": True}})
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))
    first = gh.branch_protection("main")
    second = gh.branch_protection("main")

    assert first == {"required_status_checks": {"strict": True}}
    assert second == first
    assert sent(http) == [("GET", "repos/{owner}/{repo}/branches/main/protection", None)]
    assert gh._list_cache[("branch_protection", "main")] == first
