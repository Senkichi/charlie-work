from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest
from _src_ast import parsed

import charlie_work.github as _github_module
from _fake_transport import (
    FakeAdapter,
    check_run,
    checks_reply,
    graphql_variables,
    make_github,
    ok,
    sent,
)
import charlie_work.github_capabilities as _github_capabilities
from charlie_work.github import GitHub, GitHubLike, _make_delegate, _ROUTES
from charlie_work.github_capabilities import (
    ChecksLike,
    CommentsLike,
    IssuesLike,
    LabelsLike,
    MergeBranchLike,
    PullRequestsLike,
    RepoMetaLike,
)

from _githublike_protocol_helpers import _compatible_signature, _lexical_github_defs


def test_githublike_protocol_dry_run_is_read_only_property() -> None:
    raw = inspect.getattr_static(GitHubLike, "dry_run")
    assert isinstance(raw, property), (
        f"GitHubLike.dry_run must be a read-only property so the frozen "
        f"GitHub dataclass satisfies the protocol; got {type(raw).__name__}"
    )


def test_githublike_protocol_declares_branch_protection() -> None:
    assert "branch_protection" in GitHubLike.__dict__, "GitHubLike is missing branch_protection"
    sig = inspect.signature(GitHubLike.branch_protection)
    assert list(sig.parameters) == ["self", "base"]
    assert sig.return_annotation == "dict[str, Any] | None"


def test_githublike_protocol_declares_pr_ready() -> None:
    assert "pr_ready" in GitHubLike.__dict__, "GitHubLike is missing pr_ready"
    sig = inspect.signature(GitHubLike.pr_ready)
    assert list(sig.parameters) == ["self", "number"]
    assert sig.return_annotation == "GitHubRunResult"


def test_githublike_protocol_declares_pr_close() -> None:
    assert "pr_close" in GitHubLike.__dict__, "GitHubLike is missing pr_close"
    sig = inspect.signature(GitHubLike.pr_close)
    assert list(sig.parameters) == ["self", "number"]
    assert sig.return_annotation == "GitHubRunResult"


def test_githublike_protocol_declares_pr_reopen() -> None:
    assert "pr_reopen" in GitHubLike.__dict__, "GitHubLike is missing pr_reopen"
    sig = inspect.signature(GitHubLike.pr_reopen)
    assert list(sig.parameters) == ["self", "number"]
    assert sig.return_annotation == "GitHubRunResult"


def test_githublike_protocol_declares_push_empty_commit() -> None:
    assert "push_empty_commit" in GitHubLike.__dict__, "GitHubLike is missing push_empty_commit"
    sig = inspect.signature(GitHubLike.push_empty_commit)
    assert list(sig.parameters) == ["self", "branch"]
    assert sig.return_annotation == "GitHubRunResult"


def test_github_satisfies_githublike_protocol(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    assert isinstance(gh, GitHubLike), "GitHub does not satisfy GitHubLike at runtime"

    for name in sorted(GitHubLike.__protocol_attrs__):
        if name == "dry_run":
            assert hasattr(gh, name), f"GitHub is missing attribute {name}"
            continue
        concrete = getattr(gh, name, None)
        assert callable(concrete), f"GitHub is missing or non-callable method {name}"
        proto_sig = inspect.signature(getattr(GitHubLike, name))
        concrete_sig = inspect.signature(getattr(GitHub, name))
        _compatible_signature(proto_sig, concrete_sig)


def _assert_satisfies_subprotocol(gh: GitHub, proto: type) -> None:
    assert isinstance(gh, proto), f"GitHub does not satisfy {proto.__name__} at runtime"
    for name in sorted(proto.__protocol_attrs__):
        concrete = getattr(gh, name, None)
        assert callable(concrete), f"GitHub is missing or non-callable method {name}"
        proto_sig = inspect.signature(getattr(proto, name))
        concrete_sig = inspect.signature(getattr(GitHub, name))
        _compatible_signature(proto_sig, concrete_sig)


def test_github_satisfies_commentslike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), CommentsLike)


def test_github_satisfies_labelslike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), LabelsLike)


def test_github_satisfies_checkslike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), ChecksLike)


def test_github_satisfies_repometalike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), RepoMetaLike)


def test_github_satisfies_pullrequestslike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), PullRequestsLike)


def test_github_satisfies_issueslike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), IssuesLike)


def test_github_satisfies_mergebranchlike(tmp_path: Path) -> None:
    _assert_satisfies_subprotocol(GitHub(tmp_path), MergeBranchLike)


def test_routes_names_never_collide_with_lexical_github_defs() -> None:
    colliding = set(_ROUTES) & _lexical_github_defs()
    assert not colliding, f"_ROUTES claims names GitHub already defines lexically: {colliding}"


def test_routes_names_resolve_to_callable_on_github() -> None:
    for name in _ROUTES:
        assert callable(getattr(GitHub, name, None)), (
            f"routed name {name!r} does not resolve to a callable on GitHub"
        )


def test_install_delegates_adds_only_routed_names() -> None:
    lexical = _lexical_github_defs()
    actual = {
        name
        for name, member in vars(GitHub).items()
        if not (name.startswith("__") and name.endswith("__")) and callable(member)
    }
    expected = lexical | set(_ROUTES)
    assert actual == expected, (
        f"GitHub's attribute surface drifted from lexical defs + _ROUTES: "
        f"extra={actual - expected} missing={expected - actual}"
    )


def test_make_delegate_preserves_signature_and_forwards_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeSource:
        def greet(self, name: str, *, loud: bool = False) -> str:
            raise AssertionError("the delegate must never call its signature source directly")

    calls: list[tuple[str, bool]] = []

    class _FakeCollaborator:
        def greet(self, name: str, *, loud: bool = False) -> str:
            calls.append((name, loud))
            return "spied"

    class _FakeOwner:
        def __init__(self) -> None:
            self._collab = _FakeCollaborator()

    monkeypatch.setitem(_github_module._SIGNATURE_SOURCE, "greet", _FakeSource.greet)
    delegate = _make_delegate("greet", "_collab")

    result = delegate(_FakeOwner(), "world", loud=True)
    assert result == "spied", "delegate must forward to the collaborator's method"
    assert calls == [("world", True)]

    _compatible_signature(inspect.signature(_FakeSource.greet), inspect.signature(delegate))


def test_github_isinstance_commentslike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), CommentsLike)


def test_issue_comment_and_pr_comment_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    assert "issue_comment" not in lexical
    assert "pr_comment" not in lexical
    assert hasattr(GitHub.issue_comment, "__wrapped__")
    assert hasattr(GitHub.pr_comment, "__wrapped__")


def test_comments_routes_point_at_the_comments_collaborator() -> None:
    assert _ROUTES["issue_comment"] == "_comments"
    assert _ROUTES["pr_comment"] == "_comments"


def test_issue_comment_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"id": 1})]))
    body_file = tmp_path / "comment-body.md"
    body_file.write_text("delegation test body\n", encoding="utf-8")
    gh.issue_comment(7, body_file)
    gh.pr_comment(9, body_file)

    assert sent(http) == [
        ("POST", "repos/{owner}/{repo}/issues/7/comments", {"body": "delegation test body\n"}),
        ("POST", "repos/{owner}/{repo}/issues/9/comments", {"body": "delegation test body\n"}),
    ]


def test_github_isinstance_labelslike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), LabelsLike)


def test_labels_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    moved_names = [
        "add_issue_label",
        "remove_issue_label",
        "add_pr_label",
        "remove_pr_label",
        "label_list",
        "label_create",
    ]
    for name in moved_names:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in moved_names:
        assert hasattr(getattr(GitHub, name), "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )


def test_labels_routes_point_at_the_labels_collaborator() -> None:
    for name in (
        "add_issue_label",
        "remove_issue_label",
        "add_pr_label",
        "remove_pr_label",
        "label_list",
        "label_create",
    ):
        assert _ROUTES[name] == "_labels"


def test_add_issue_label_delegate_forwards_through_run_bool(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([{"name": "bug"}])]))
    result = gh.add_issue_label(7, "bug")

    assert result is True
    assert sent(http) == [("POST", "repos/{owner}/{repo}/issues/7/labels", {"labels": ["bug"]})]


def test_label_list_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([{"name": "bug"}])]))
    result = gh.label_list()

    assert result == [{"name": "bug"}]
    assert sent(http) == [("GET", "repos/{owner}/{repo}/labels", None)]
    assert dict(http.api_requests[0].query) == {"per_page": "100"}  # type: ignore[union-attr]


def test_github_isinstance_checkslike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), ChecksLike)


def test_checks_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    moved_names = [
        "pr_checks",
        "check_run_annotations",
        "commit_check_runs",
        "actions_job",
        "workflow_runs_for_head",
        "check_graphql_rate_limit",
    ]
    for name in moved_names:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in moved_names:
        assert hasattr(getattr(GitHub, name), "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )


def test_checks_routes_point_at_the_checks_collaborator() -> None:
    for name in (
        "pr_checks",
        "check_run_annotations",
        "commit_check_runs",
        "actions_job",
        "workflow_runs_for_head",
        "check_graphql_rate_limit",
    ):
        assert _ROUTES[name] == "_checks"


def test_check_graphql_rate_limit_delegate_forwards_through_run(tmp_path: Path) -> None:
    payload = {"resources": {"graphql": {"remaining": 5000, "reset": 1699999999}}}
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(payload)]))
    result = gh.check_graphql_rate_limit()

    assert result == (True, 5000, 1699999999)
    assert sent(http) == [("GET", "rate_limit", None)]


def test_pr_checks_delegate_forwards_through_run(tmp_path: Path) -> None:
    link = "https://github.com/o/r/actions/runs/1/job/42"
    reply = checks_reply(check_run("build", "SUCCESS", link))
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    result = gh.pr_checks(5)

    assert result == [
        {
            "name": "build",
            "state": "SUCCESS",
            "bucket": "pass",
            "link": link,
            "databaseId": 42,
            "runId": 1,
        }
    ]
    (request,) = http.api_requests
    assert graphql_variables(request) == {
        "owner": "octo",
        "name": "hello",
        "number": 5,
        "after": None,
    }


def test_github_isinstance_repometalike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), RepoMetaLike)


def test_repometa_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    moved_names = [
        "name_with_owner",
        "compare",
        "compare_diff",
        "commit",
        "invalidate_list_cache",
    ]
    for name in moved_names:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in moved_names:
        assert hasattr(getattr(GitHub, name), "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )


def test_repometa_routes_point_at_the_repo_meta_collaborator() -> None:
    for name in (
        "name_with_owner",
        "compare",
        "compare_diff",
        "commit",
        "invalidate_list_cache",
    ):
        assert _ROUTES[name] == "_repo_meta"


def test_invalidate_list_cache_delegate_forwards_to_owner_shared_cache(
    tmp_path: Path,
) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache["probe"] = "stale-value"
    assert gh._list_cache

    gh.invalidate_list_cache()

    assert gh._list_cache == {}, "invalidate_list_cache must clear the owner's shared _list_cache"
    assert gh._repo_meta.__dict__.get("_list_cache") is None


def test_commit_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"sha": "abc123", "parents": []})])
    )
    result = gh.commit("abc123")

    assert isinstance(result, _github_module.GitHubRunResult)
    assert result.ok is True
    assert result.value == {"sha": "abc123", "parents": []}
    assert sent(http) == [("GET", "repos/{owner}/{repo}/commits/abc123", None)]


def test_compare_delegate_forwards_through_run(tmp_path: Path) -> None:
    payload = {"base_commit": {"sha": "base1"}, "merge_base_commit": {"sha": "mb1"}}
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(payload)]))
    result = gh.compare("main", "feature")

    assert result == payload
    assert sent(http) == [("GET", "repos/{owner}/{repo}/compare/main...feature", None)]


def test_compare_diff_delegate_forwards_through_run(tmp_path: Path) -> None:
    diff_text = "diff --git a/x b/x\n+added line\n"
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(diff_text)]))
    result = gh.compare_diff("main", "feature")

    assert result == diff_text.strip()
    assert sent(http) == [("GET", "repos/{owner}/{repo}/compare/main...feature", None)]
    assert http.api_requests[0].accept == "application/vnd.github.v3.diff"  # type: ignore[union-attr]


def test_name_with_owner_delegate_forwards_through_run(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"full_name": "Senkichi/charlie-work"})])
    )

    result = gh.name_with_owner()

    assert result == "Senkichi/charlie-work"
    assert sent(http) == [("GET", "repos/octo/hello", None)]


def test_name_with_owner_delegate_raises_githuberror_on_bad_shape(tmp_path: Path) -> None:
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"unexpected": "shape"})]))

    with pytest.raises(_github_module.GitHubError, match="full_name"):
        gh.name_with_owner()


def test_every_capability_module_declares_future_annotations() -> None:
    pkg_dir = Path(_github_capabilities.__file__).parent
    modules = sorted(pkg_dir.glob("*.py"))
    assert modules, "no github_capabilities modules found to check"
    for path in modules:
        tree = parsed(path)
        has_future_annotations = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )
        assert has_future_annotations, (
            f"{path.name} is missing `from __future__ import annotations` "
            f"(required by design doc Section 3.1 for delegate signature fidelity)"
        )
