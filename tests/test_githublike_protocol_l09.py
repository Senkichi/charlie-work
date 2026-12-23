from __future__ import annotations

import ast
import inspect
import json
import time
from pathlib import Path

import pytest
from _src_ast import parsed

import charlie_work.github as _github_module
from _fake_transport import FakeAdapter, checks_reply, make_github, ok
from charlie_work.github_transport import Adapters
from charlie_work.github_transport.outcome import GraphQLError, Response
from charlie_work.config import ConfigError, RuntimeConfig
from charlie_work.github import GitHub, GitHubLike, _ROUTES
from charlie_work.github_capabilities.transport import Transport
from charlie_work.github_delegation import _build_routes

from _githublike_protocol_helpers import _compatible_signature, _lexical_github_defs

TRANSPORT_MOVED_MEMBERS = (
    "_list_json",
    "_repo_owner_name",
    "_graphql_query",
    "_graphql_issue_states",
    "_graphql_issue_dependencies",
    "_normalize_rest_pr",
    "_max_retries",
    "_retry_base_seconds",
    "_timeout_seconds",
    "validate_field_lists",
)

GITHUB_STAYING_MEMBERS = ("__post_init__", "run", "ci_fleet_client")


def test_github_isinstance_githublike(tmp_path: Path) -> None:
    assert isinstance(GitHub(tmp_path), GitHubLike)


def test_transport_members_are_not_lexical_github_defs() -> None:
    lexical = _lexical_github_defs()
    for name in TRANSPORT_MOVED_MEMBERS:
        assert name not in lexical, f"{name} is still a lexical GitHub def"
    for name in TRANSPORT_MOVED_MEMBERS:
        delegate = getattr(GitHub, name)
        assert hasattr(delegate, "__wrapped__"), (
            f"GitHub.{name} does not look like an installed delegate"
        )
        assert delegate.__wrapped__ is vars(Transport)[name], (
            f"GitHub.{name}.__wrapped__ does not point at Transport.{name}"
        )
    for name in GITHUB_STAYING_MEMBERS:
        if name.startswith("__"):
            continue
        assert name in lexical, f"{name} unexpectedly left GitHub's lexical body"
        assert not hasattr(getattr(GitHub, name), "__wrapped__"), (
            f"GitHub.{name} looks like a delegate, but it must stay a real method"
        )


def test_github_direct_def_count_is_two() -> None:
    tree = parsed(Path(_github_module.__file__))
    (github_cls,) = [
        n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "GitHub"
    ]
    all_defs = {
        child.name
        for child in github_cls.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert all_defs == set(GITHUB_STAYING_MEMBERS), all_defs


def test_transport_routes_point_at_the_transport_collaborator() -> None:
    for name in TRANSPORT_MOVED_MEMBERS:
        assert _ROUTES[name] == "_transport"


def test_build_routes_matches_module_level_routes() -> None:
    routes, signature_source = _build_routes()
    assert routes == _ROUTES
    for name in TRANSPORT_MOVED_MEMBERS:
        assert signature_source[name] is vars(Transport)[name]


def test_transport_members_signature_compatible() -> None:
    for name in TRANSPORT_MOVED_MEMBERS:
        transport_sig = inspect.signature(getattr(Transport, name))
        delegate_sig = inspect.signature(getattr(GitHub, name))
        _compatible_signature(transport_sig, delegate_sig)


def test_max_retries_retry_base_seconds_timeout_seconds_have_no_decorator() -> None:
    src = inspect.getsource(Transport)
    tree = ast.parse(src)
    (transport_cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    for node in transport_cls.body:
        if isinstance(node, ast.FunctionDef) and node.name in (
            "_max_retries",
            "_retry_base_seconds",
            "_timeout_seconds",
        ):
            assert node.decorator_list == [], f"{node.name} unexpectedly has a decorator"


def test_retry_knobs_read_from_runtime_config_through_delegates(tmp_path: Path) -> None:
    from charlie_work.config import RuntimeConfig

    gh_default = GitHub(tmp_path)
    assert gh_default._max_retries() == 3
    assert gh_default._retry_base_seconds() == 1.0
    assert gh_default._timeout_seconds() == 30.0

    gh_configured = GitHub(
        tmp_path,
        runtime=RuntimeConfig(
            gh_max_retries=7, gh_retry_base_seconds=0.5, gh_timeout_seconds=42.0
        ),
    )
    assert gh_configured._max_retries() == 7
    assert gh_configured._retry_base_seconds() == 0.5
    assert gh_configured._timeout_seconds() == 42.0


def test_retry_constants_read_through_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)

    gh, http, _ = make_github(
        tmp_path,
        http=FakeAdapter("http", [ok("Bad Gateway", status=502)]),
        runtime=RuntimeConfig(gh_max_retries=2, gh_retry_base_seconds=0.01),
    )
    with pytest.raises(_github_module.GitHubError):
        gh.run(["api", "repos/{owner}/{repo}/issues"])

    assert len(http.api_requests) == 3


def test_run_stays_lexical_not_a_delegate() -> None:
    assert "run" in GitHub.__dict__
    assert not hasattr(GitHub.__dict__["run"], "__wrapped__")


def test_normalize_rest_pr_delegate_reachable(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    pr = {
        "number": 5,
        "title": "t",
        "body": "b",
        "head": {"ref": "feature", "sha": "abc123", "repo": {"full_name": "o/r"}},
        "base": {"repo": {"full_name": "o/r"}},
        "merge_commit_sha": "def456",
    }
    result = gh._normalize_rest_pr(pr)
    assert result == {
        "number": 5,
        "title": "t",
        "body": "b",
        "headRefName": "feature",
        "isCrossRepository": False,
        "state": "MERGED",
        "headRefOid": "abc123",
        "mergeCommitOid": "def456",
        "mergedAt": None,
    }


def test_pr_checks_fallback_delegate_reachable(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [checks_reply()]))

    assert not hasattr(GitHub, "_pr_checks_fallback")
    assert gh.pr_checks(1) == []
    assert len(http.api_requests) == 1


def test_repo_owner_name_delegate_uses_owner_shared_list_cache(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    assert gh._transport._list_cache is gh._list_cache

    gh._list_cache[("_repo_owner_name",)] = ("cached-owner", "cached-repo")
    assert gh._repo_owner_name() == ("cached-owner", "cached-repo")
    assert gh._transport.__dict__.get("_list_cache") is None


def test_validate_field_lists_import_depth_fix_reaches_real_config_error(
    tmp_path: Path,
) -> None:
    reply = Response(
        200,
        (),
        '{"data": null}',
        "http",
        graphql_errors=(
            GraphQLError("Field 'bogus' doesn't exist on type 'Issue'", "undefinedField"),
        ),
    )
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    with pytest.raises(ConfigError) as excinfo:
        gh.validate_field_lists()
    assert type(excinfo.value) is ConfigError


class _SubclassOverridesRepoOwnerName(GitHub):
    def _repo_owner_name(self) -> tuple[str, str]:
        return ("subclass-owner", "subclass-repo")


def test_subclass_override_of_repo_owner_name_is_bypassed_by_graphql_query(
    tmp_path: Path,
) -> None:
    http = FakeAdapter("http", [ok({"data": {}})])
    gh = _SubclassOverridesRepoOwnerName(
        tmp_path,
        runtime=RuntimeConfig(),
        adapters=Adapters(http=http, gh=FakeAdapter("gh", token="tok-1")),
    )

    assert gh._repo_owner_name() == ("subclass-owner", "subclass-repo")

    gh._list_cache[("_repo_owner_name",)] = ("real-owner", "real-repo")

    gh._graphql_query("query { viewer { login } }")

    [request] = http.api_requests
    variables = json.loads(request.variables)  # type: ignore[union-attr]
    assert variables == {"owner": "real-owner", "name": "real-repo"}


def test_graphql_issue_states_and_dependencies_call_through_transport_internals(
    tmp_path: Path,
) -> None:
    states = ok({"data": {"repository": {"s_1": {"number": 1, "state": "OPEN"}}}})
    deps = ok(
        {
            "data": {
                "repository": {
                    "i_1": {
                        "number": 1,
                        "blockedBy": {"nodes": [{"number": 2, "state": "OPEN"}], "pageInfo": {}},
                    }
                }
            }
        }
    )
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [states, deps]))
    gh._list_cache[("_repo_owner_name",)] = ("o", "r")

    assert gh._graphql_issue_states([1]) == {1: True}
    assert gh._graphql_issue_dependencies([1]) == {1: [2]}
    assert gh._list_cache[("issue_open", 2)] is True
    assert [json.loads(r.variables) for r in http.api_requests] == [  # type: ignore[union-attr]
        {"owner": "o", "name": "r"},
        {"owner": "o", "name": "r"},
    ]
