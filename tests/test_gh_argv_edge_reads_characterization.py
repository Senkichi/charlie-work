"""Characterization pins for the GitHub reads still reached through the legacy argv edge.

Every case drives the production caller over a real ``GitHub`` client whose transport is
scripted, so the wire request and caller-visible outcome survive the named-operation
migration even when the argv spelling underneath them is gone.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from _fake_transport import (
    FakeAdapter,
    connection_page,
    graphql_failure,
    graphql_ok,
    graphql_variables,
    make_github,
    ok,
    sent,
)
from _fakes_github import FakeGitHub
from charlie_work import doctor
from charlie_work.aggregate_job_heal import _open_prs
from charlie_work.config import OrchestratorConfig
from charlie_work.doctor import run_doctor
from charlie_work.github import (
    RECONCILE_ISSUE_FIELDS,
    RECONCILE_PR_FIELDS,
    GitHubError,
)
from charlie_work.github_capabilities._field_probes import field_list_probes
from charlie_work.github_capabilities.issues import get_github_issue_dependencies
from charlie_work.github_transport import (
    CliCommand,
    CliRequest,
    GraphQLRequest,
    Response,
    RestRequest,
)
from charlie_work.github_transport.capability import resolve_capability
from charlie_work.github_transport.json_read import JsonRead
from charlie_work.instrumentation import close_db
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.merge_path import gather
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import _fetch_issues, _fetch_prs
from charlie_work.supervise import _self_deploy_state_path
from charlie_work.workflow import _collect_external_findings
from charlie_work.worktree_closed_reclaim import issue_confirmed_closed
from charlie_work.worktree_pr_lanes import pr_lane_verdict
from charlie_work.worktree_pr_lookup import _pr_number_for_head_branch

_REPO = "repos/octo/hello"
_WIRE_REPO = "repos/{owner}/{repo}"
_EMPTY_CONNECTION = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}


def _scripted_github(tmp_path: Path, handler: Any) -> tuple[Any, FakeAdapter, list[str]]:
    """A real client over *handler*, with the spend label recorded at send time."""
    labels: list[str] = []

    def recording(request: Any) -> Any:
        labels.append(resolve_capability(request))
        return handler(request)

    http = FakeAdapter("http", handler=recording)
    gh_adapter = FakeAdapter("gh", token="tok-1", handler=recording)
    gh, http, _gh_adapter = make_github(tmp_path, http=http, gh=gh_adapter)
    return gh, http, labels


def _rest_wire(adapter: FakeAdapter) -> list[tuple[str, str, dict[str, str]]]:
    """``(method, route, query)`` for REST requests, with the seeded slug abstracted."""
    wire = []
    for (method, route, _body), request in zip(sent(adapter), adapter.api_requests, strict=True):
        if isinstance(request, RestRequest):
            wire.append((method, route, dict(request.query)))
    return wire


def _page(page: int, size: int = 100) -> list[dict[str, int]]:
    return [{"number": number} for number in range((page - 1) * size, page * size)]


def _listing_client(tmp_path: Path, family: str) -> tuple[Any, FakeAdapter, list[str]]:
    def handler(request: Any) -> Any:
        page = int(dict(request.query)["page"])
        rows = _page(1) if page == 1 else [{"number": 100}]
        assert request.route == f"{_REPO}/{family}"
        return ok(rows)

    return _scripted_github(tmp_path, handler)


def _human_item(body: str, *, stamp: str, timestamp_field: str = "created_at") -> dict[str, Any]:
    return {
        "user": {"login": "h", "type": "User"},
        "body": body,
        timestamp_field: stamp,
    }


def _comment_pages(stamp: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    first = _human_item("first", stamp=stamp)
    second = _human_item("second", stamp=stamp)
    headers = {
        "Link": '<https://api.github.com/repos/octo/hello/issues/5/comments?page=2>; rel="next"'
    }
    return first, second, headers


def _discussion_handler(first: dict[str, Any], second: dict[str, Any], headers: dict[str, str]):
    def handler(request: Any) -> Any:
        if request.route == f"{_REPO}/issues/5/comments":
            if dict(request.query).get("page") == "2":
                return ok([second])
            return ok([first], headers=headers)
        if request.route == f"{_REPO}/pulls/5/reviews":
            return ok(
                [
                    _human_item(
                        "review body",
                        stamp=first["created_at"],
                        timestamp_field="submitted_at",
                    )
                ]
            )
        if request.route == f"{_REPO}/pulls/5/comments":
            return ok({"message": "Validation Failed"}, status=422)
        raise AssertionError(f"unscripted request: {request}")

    return handler


def _doctor_rows(gh: Any) -> dict[str, tuple[bool, str, str]]:
    rows: dict[str, tuple[bool, str, str]] = {}

    def add(name: str, passed: bool, detail: str, *, severity: str = "error") -> None:
        rows[name] = (passed, detail, severity)

    doctor._validate_gh_field_lists(add, gh)
    return rows


def _doctor_client(tmp_path: Path, graphql_reply: Any) -> tuple[Any, FakeAdapter, list[str]]:
    def handler(request: Any) -> Any:
        if isinstance(request, RestRequest) and request.route == f"{_REPO}/labels":
            return ok([{"name": "agent:queued"}])
        if isinstance(request, RestRequest) and request.route == f"{_REPO}/actions/runs":
            return ok({"workflow_runs": []})
        if isinstance(request, GraphQLRequest):
            return graphql_reply
        return ok([])

    return _scripted_github(tmp_path, handler)


def _doctor_empty_client(tmp_path: Path) -> tuple[Any, FakeAdapter, list[str]]:
    return _doctor_client(
        tmp_path,
        graphql_ok(
            {"repository": {"pullRequests": _EMPTY_CONNECTION, "issues": _EMPTY_CONNECTION}}
        ),
    )


def _run_doctor_for_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_reply: Any
) -> tuple[Any, list[str]]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)

    def handler(request: Any) -> Any:
        if isinstance(request, CliRequest) and request.command is CliCommand.AUTH_STATUS:
            return auth_reply
        return ok([])

    gh, _http, labels = _scripted_github(repo_root, handler)
    config = OrchestratorConfig()
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/gh" if name == "gh" else None)
    monkeypatch.setattr(doctor, "orchestrator_root", lambda: repo_root)
    try:
        _ok, checks = run_doctor(
            repo_root,
            paths,
            config,
            None,
            gh,
            fleet_dir_override=str(tmp_path / "fleet"),
        )
    finally:
        close_db(paths.state_file)
        close_db(_self_deploy_state_path(repo_root))
    return next(check for check in checks if check.name == "gh auth"), labels


@pytest.mark.parametrize(
    ("caller", "family"),
    [(_fetch_prs, "pulls"), (_fetch_issues, "issues")],
    ids=["fetch_prs", "fetch_issues"],
)
def test_complete_listings_page_until_short(tmp_path: Path, caller: Any, family: str) -> None:
    gh, adapter, _labels = _listing_client(tmp_path, family)

    rows = caller(gh)

    assert len(rows) == 101
    assert _rest_wire(adapter) == [
        (
            "GET",
            f"{_WIRE_REPO}/{family}",
            {"state": "all", "per_page": "100", "page": "1"},
        ),
        (
            "GET",
            f"{_WIRE_REPO}/{family}",
            {"state": "all", "per_page": "100", "page": "2"},
        ),
    ]


def test_fetch_prs_empty_first_page_is_empty(tmp_path: Path) -> None:
    gh, adapter, _labels = _scripted_github(tmp_path, lambda _request: ok([]))

    assert _fetch_prs(gh) == []
    assert len(_rest_wire(adapter)) == 1


@pytest.mark.parametrize(
    ("caller", "family"),
    [(_fetch_prs, "pulls"), (_fetch_issues, "issues")],
    ids=["fetch_prs", "fetch_issues"],
)
def test_complete_listing_unreadable_is_not_empty(
    tmp_path: Path, caller: Any, family: str
) -> None:
    del family
    gh, _adapter, _labels = _scripted_github(tmp_path, lambda _request: ok({"message": "x"}))

    with pytest.raises(GitHubError, match="refusing to treat an unreadable"):
        caller(gh)


def test_fetch_prs_on_local_file_backend_is_empty(tmp_path: Path) -> None:
    gh = LocalFileGitHub(tmp_path, tmp_path / "issues")

    assert _fetch_prs(gh) == []


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"number": 1, "html_url": "u"}, {"number": 1, "url": "u"}),
        (
            {"number": 1, "html_url": "u", "pull_request": {}},
            {"number": 1, "url": "u", "pull_request": {}},
        ),
    ],
    ids=["pull_request_rows_dropped", "empty_pull_request_value_kept"],
)
def test_fetch_issues_drops_only_truthy_pull_request_values(
    tmp_path: Path, row: dict[str, Any], expected: dict[str, Any]
) -> None:
    answer = [row, {"number": 2, "pull_request": {"url": "p"}}]
    gh, _adapter, _labels = _scripted_github(tmp_path, lambda _request: ok(answer))

    assert _fetch_issues(gh) == [expected]


def test_open_prs_are_capped_at_ten_pages(tmp_path: Path) -> None:
    def handler(request: Any) -> Any:
        assert request.route == f"{_REPO}/pulls"
        return ok(_page(1))

    gh, adapter, _labels = _scripted_github(tmp_path, handler)

    rows = _open_prs(gh)

    assert len(rows) == 1000
    assert _rest_wire(adapter) == [
        (
            "GET",
            f"{_WIRE_REPO}/pulls",
            {"state": "open", "per_page": "100", "page": str(page)},
        )
        for page in range(1, 11)
    ]


def test_open_prs_refuses_a_non_list_answer(tmp_path: Path) -> None:
    gh, _adapter, _labels = _scripted_github(tmp_path, lambda _request: ok({"message": "x"}))

    with pytest.raises(GitHubError, match="not a list"):
        _open_prs(gh)


def test_collect_external_findings_reads_pages_and_a_failed_surface_as_empty(
    tmp_path: Path,
) -> None:
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    first, second, headers = _comment_pages(stamp)
    gh, adapter, _labels = _scripted_github(tmp_path, _discussion_handler(first, second, headers))

    assert _collect_external_findings(gh, 5) == ["first", "second", "review body"]
    assert _rest_wire(adapter) == [
        ("GET", f"{_WIRE_REPO}/issues/5/comments", {"per_page": "100"}),
        ("GET", f"{_WIRE_REPO}/issues/5/comments", {"page": "2"}),
        ("GET", f"{_WIRE_REPO}/pulls/5/reviews", {"per_page": "100"}),
        ("GET", f"{_WIRE_REPO}/pulls/5/comments", {"per_page": "100"}),
    ]


def test_pr_issue_comments_keep_failure_distinct(tmp_path: Path) -> None:
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    first, second, headers = _comment_pages(stamp)

    def pages(request: Any) -> Any:
        if dict(request.query).get("page") == "2":
            return ok([second])
        return ok([first], headers=headers)

    gh, _adapter, _labels = _scripted_github(tmp_path, pages)
    assert gather._pr_issue_comments(gh, 5) == [first, second]

    failing, _failing_adapter, _failing_labels = _scripted_github(
        tmp_path, lambda _request: ok({"message": "Not Found"}, status=404)
    )
    assert gather._pr_issue_comments(failing, 5) is None


def test_issue_dependencies_success_is_cached(tmp_path: Path) -> None:
    answer = [
        {"number": 4, "repository_url": "https://api.github.com/repos/octo/hello"},
        {"number": 9},
    ]
    gh, adapter, _labels = _scripted_github(tmp_path, lambda _request: ok(answer))

    assert get_github_issue_dependencies(gh, 3) == [4, 9]
    assert get_github_issue_dependencies(gh, 3) == [4, 9]
    assert gh._list_cache[("issue_dependencies", 3)] == [4, 9]
    assert _rest_wire(adapter) == [("GET", f"{_WIRE_REPO}/issues/3/dependencies/blocked_by", {})]


@pytest.mark.parametrize("answer", [[], {"documentation_url": "x"}], ids=["empty_list", "object"])
def test_issue_dependencies_empty_answers_are_cached(tmp_path: Path, answer: Any) -> None:
    gh, adapter, _labels = _scripted_github(tmp_path, lambda _request: ok(answer))

    assert get_github_issue_dependencies(gh, 3) == []
    assert get_github_issue_dependencies(gh, 3) == []
    assert gh._list_cache[("issue_dependencies", 3)] == []
    assert len(_rest_wire(adapter)) == 1


@pytest.mark.parametrize("status", [404, 410, 422])
def test_issue_dependencies_failure_is_not_cached(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    gh, adapter, _labels = _scripted_github(
        tmp_path, lambda _request: ok({"message": "no"}, status=status)
    )

    with caplog.at_level(logging.WARNING, logger="charlie_work.github_capabilities.issues"):
        assert get_github_issue_dependencies(gh, 3) == []
        assert get_github_issue_dependencies(gh, 3) == []

    assert len(_rest_wire(adapter)) == 2
    assert ("issue_dependencies", 3) not in gh._list_cache
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        message.startswith("GitHub dependencies API failed for issue") for message in messages
    )


@pytest.mark.parametrize(
    ("nodes", "expected"),
    [
        ([], (None, "no PR found for head branch")),
        ([{"number": 4}], (4, None)),
        (
            [{"number": 4}, {"number": 5}],
            (None, "2 PRs share head branch; cannot pick one"),
        ),
    ],
    ids=["zero", "one", "two"],
)
def test_head_branch_lookup_match_count(
    tmp_path: Path, nodes: list[dict[str, int]], expected: tuple[int | None, str | None]
) -> None:
    gh, adapter, _labels = _scripted_github(
        tmp_path, lambda _request: connection_page("pullRequests", nodes)
    )

    assert _pr_number_for_head_branch(gh, "agent/issue-7-x") == expected
    variables = graphql_variables(adapter.api_requests[0])
    assert variables["head"] == "agent/issue-7-x"
    assert variables["states"] is None


def test_head_branch_lookup_failure_shapes(tmp_path: Path) -> None:
    gh, _adapter, _labels = _scripted_github(
        tmp_path, lambda _request: ok({"message": "Validation Failed"}, status=422)
    )

    number, detail = _pr_number_for_head_branch(gh, "agent/issue-7-x")
    assert number is None
    assert detail is not None and detail.startswith("head-branch PR lookup failed: ")

    assert _pr_number_for_head_branch(FakeGitHub(), "agent/issue-7-x") == (
        None,
        "head-branch PR lookup failed: unknown",
    )


@pytest.mark.parametrize(
    ("state_merged", "expected_reason"),
    [
        (False, "PR not merged"),
        (True, "state.json says merged but gh pr view did not confirm MERGED"),
    ],
)
def test_pr_lane_verdict_unmerged_view_does_not_touch_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_merged: bool,
    expected_reason: str,
) -> None:
    def no_git(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("git was touched")

    monkeypatch.setattr("charlie_work.worktree.run_captured", no_git)
    reply = graphql_ok(
        {"repository": {"pullRequest": {"state": "OPEN", "mergedAt": None, "headRefOid": "abc"}}}
    )
    gh, _adapter, _labels = _scripted_github(tmp_path, lambda _request: reply)

    verdict = pr_lane_verdict(
        tmp_path,
        tmp_path / "wt",
        "agent/x",
        4,
        state_merged,
        OrchestratorConfig(),
        gh,
    )

    assert verdict.decline_reason == expected_reason
    assert verdict.terminal is False


def test_pr_lane_verdict_view_unavailable(tmp_path: Path) -> None:
    gh, _adapter, _labels = _scripted_github(
        tmp_path, lambda _request: ok({"message": "Not Found"}, status=404)
    )

    verdict = pr_lane_verdict(
        tmp_path, tmp_path / "wt", "agent/x", 4, False, OrchestratorConfig(), gh
    )

    assert verdict.decline_reason == (
        "gh pr view unavailable; cannot confirm merge status: gh: Not Found (HTTP 404)"
    )
    assert verdict.terminal is False


@pytest.mark.parametrize(
    ("state", "expected"),
    [("CLOSED", True), ("OPEN", False), (None, False)],
    ids=["closed", "open", "http_422"],
)
def test_issue_confirmed_closed_only_closed_confirms(
    tmp_path: Path, state: str | None, expected: bool
) -> None:
    if state is None:
        reply = ok({"message": "Validation Failed"}, status=422)
    else:
        reply = graphql_ok({"repository": {"issueOrPullRequest": {"state": state}}})
    gh, _adapter, _labels = _scripted_github(tmp_path, lambda _request: reply)

    assert issue_confirmed_closed(gh, 3) is expected


@pytest.mark.parametrize("backend", ["fake", "local"])
def test_issue_confirmed_closed_inactive_backends(tmp_path: Path, backend: str) -> None:
    gh = FakeGitHub() if backend == "fake" else LocalFileGitHub(tmp_path, tmp_path / "issues")

    assert issue_confirmed_closed(gh, 3) is False


def test_doctor_field_list_probes_pass(tmp_path: Path) -> None:
    gh, _adapter, _labels = _doctor_empty_client(tmp_path)
    rows = _doctor_rows(gh)
    probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)

    assert len(rows) == len(probes)
    for constant, fields, _probe in probes:
        passed, detail, _severity = rows[f"gh field list: {constant}"]
        assert passed is True
        assert detail == f"valid ({len(fields.split(','))} fields)"


def test_doctor_field_list_field_errors_are_named_invalid(tmp_path: Path) -> None:
    reply = graphql_failure("Field 'bogus' doesn't exist on type 'PullRequest'", "undefinedField")
    gh, _adapter, _labels = _doctor_client(tmp_path, reply)
    rows = _doctor_rows(gh)

    for constant, _fields, probe in field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS):
        passed, detail, _severity = rows[f"gh field list: {constant}"]
        if isinstance(probe, JsonRead):
            assert passed is False
            assert detail == "invalid field(s): bogus"
        else:
            assert passed is True


def test_doctor_field_list_non_field_failure_is_not_a_field_error(tmp_path: Path) -> None:
    gh, _adapter, _labels = _doctor_client(
        tmp_path, ok({"message": "Validation Failed"}, status=422)
    )
    rows = _doctor_rows(gh)

    for constant, _fields, probe in field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS):
        if isinstance(probe, JsonRead):
            assert rows[f"gh field list: {constant}"][:2] == (
                False,
                "probe failed (not a field error): gh: Validation Failed (HTTP 422)",
            )
        else:
            assert rows[f"gh field list: {constant}"][0] is True


@pytest.mark.parametrize("authenticated", [True, False], ids=["authenticated", "failure_text"])
def test_doctor_auth_status_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authenticated: bool
) -> None:
    reply = (
        ok("Logged in")
        if authenticated
        else Response(1, (), "You are not logged into any GitHub hosts.", "gh", returncode=1)
    )

    row, _labels = _run_doctor_for_auth(tmp_path, monkeypatch, reply)

    assert row.ok is authenticated
    if authenticated:
        assert row.detail == "authenticated"
    else:
        assert "You are not logged into any GitHub hosts." in row.detail


@pytest.mark.parametrize(
    ("read", "expected_label"),
    [
        ("fetch_prs", "listings"),
        ("open_prs", "listings"),
        ("fetch_issues", "listings"),
        ("issue_comments", "comments"),
        ("review_bodies", "comments"),
        ("inline_comments", "comments"),
        ("blocked_by", "lookups"),
        ("head_branch", "lookups"),
        ("pr_view", "lookups"),
        ("issue_state", "lookups"),
        ("doctor_issue_list", "diagnostics"),
        ("doctor_pr_list", "diagnostics"),
        ("auth_status", "diagnostics"),
    ],
    # why: collect-only leaf identity is the pre-migration id, not the row's current expectation.
    ids=(
        "fetch_prs-rest.pulls",
        "open_prs-rest.pulls",
        "fetch_issues-rest.issues",
        "issue_comments-rest.issues",
        "review_bodies-rest.pulls",
        "inline_comments-rest.pulls",
        "blocked_by-rest.issues",
        "head_branch-gh.pr_list",
        "pr_view-gh.pr_view",
        "issue_state-gh.issue_view",
        "doctor_issue_list-gh.issue_list",
        "doctor_pr_list-gh.pr_list",
        "auth_status-gh.auth_status",
    ),
)
def test_spend_label_today(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    expected_label: str,
) -> None:
    def handler(request: Any) -> Any:
        if isinstance(request, CliRequest):
            return ok("Logged in")
        if isinstance(request, GraphQLRequest):
            return graphql_ok(
                {
                    "repository": {
                        "pullRequests": _EMPTY_CONNECTION,
                        "issues": _EMPTY_CONNECTION,
                        "pullRequest": {"state": "OPEN", "mergedAt": None, "headRefOid": "abc"},
                        "issueOrPullRequest": {"state": "OPEN"},
                    }
                }
            )
        if isinstance(request, RestRequest) and request.route == f"{_REPO}/labels":
            return ok([{"name": "agent:queued"}])
        if isinstance(request, RestRequest) and request.route == f"{_REPO}/actions/runs":
            return ok({"workflow_runs": []})
        return ok([])

    gh, _adapter, labels = _scripted_github(tmp_path, handler)
    if read == "fetch_prs":
        _fetch_prs(gh)
    elif read == "open_prs":
        _open_prs(gh)
    elif read == "fetch_issues":
        _fetch_issues(gh)
    elif read == "issue_comments":
        gh.pr_discussion(5)
    elif read == "review_bodies":
        gh.pr_discussion(5, "reviews")
    elif read == "inline_comments":
        gh.pr_discussion(5, "review_comments")
    elif read == "blocked_by":
        get_github_issue_dependencies(gh, 3)
    elif read == "head_branch":
        _pr_number_for_head_branch(gh, "agent/issue-7-x")
    elif read == "pr_view":
        pr_lane_verdict(tmp_path, tmp_path / "wt", "agent/x", 4, False, OrchestratorConfig(), gh)
    elif read == "issue_state":
        issue_confirmed_closed(gh, 3)
    elif read.startswith("doctor_"):
        _doctor_rows(gh)
    elif read == "auth_status":
        _row, auth_labels = _run_doctor_for_auth(tmp_path, monkeypatch, ok("Logged in"))
        assert auth_labels[0] == expected_label
        assert auth_labels.count(expected_label) == 1
        return
    else:
        raise AssertionError(f"unknown read {read}")

    if read.startswith("doctor_"):
        probe_count = len(field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS))
        assert labels == [expected_label] * probe_count
    else:
        assert labels == [expected_label]
