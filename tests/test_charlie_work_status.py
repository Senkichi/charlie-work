from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from _fake_transport import (
    FakeAdapter,
    connection_page,
    graphql_failure,
    graphql_ok,
    graphql_variables,
    make_github,
    ok,
)
from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig
from charlie_work.github_transport import GraphQLRequest, Request, Response, RestRequest
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_status_aggregates_counts(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    result = app.status()

    assert result.ok is True
    assert result.data["ready_issue_count"] == 1
    assert result.data["available_issue_count"] == 1
    assert result.data["open_linked_pr_count"] == 1


def test_status_includes_blocked_section(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithBlockers(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 752,
                    "title": "Dependent issue",
                    "url": "https://example.test/issues/752",
                    "body": "Blocked by #743",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
                {
                    "number": 743,
                    "title": "Blocker issue",
                    "url": "https://example.test/issues/743",
                    "body": "Foundation work",
                    "labels": [],
                    "state": "OPEN",
                },
            ]

        def issue_list(self, labels=None, state=None):
            if isinstance(labels, str):
                ready_label = labels
                return [
                    issue
                    for issue in self.issues
                    if ready_label in [label["name"] for label in issue.get("labels", [])]
                ]
            elif labels:
                return [
                    issue
                    for issue in self.issues
                    if any(
                        label in [label_obj["name"] for label_obj in issue.get("labels", [])]
                        for label in labels
                    )
                ]
            return self.issues

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return {743}

    fake_gh = FakeGitHubWithBlockers()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.status()

    assert "blocked" in result.data
    assert len(result.data["blocked"]) == 1
    assert result.data["blocked"][0]["issue"] == 752
    assert result.data["blocked"][0]["blockers"] == [743]

    assert result.data["available_issue_count"] == 0


def test_status_prefetch_uses_batched_graphql_for_blocker_data(
    monkeypatch, tmp_path: Path
) -> None:
    def make_issue(number: int) -> dict[str, Any]:
        return {
            "number": number,
            "title": f"Issue {number}",
            "url": f"https://example.test/issues/{number}",
            "body": "",
            "labels": {"nodes": [{"name": "automated-ready"}]},
            "author": {"__typename": "User", "login": "tester"},
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
            "state": "OPEN",
        }

    ready_issues = [make_issue(887), make_issue(888)]
    blocked_by = {
        "nodes": [{"number": 886, "state": "OPEN"}],
        "pageInfo": {"hasNextPage": False},
    }

    def handler(request: Request) -> Response:
        if isinstance(request, RestRequest):
            if request.route.endswith("/actions/runs"):
                return ok({"workflow_runs": []})
            if request.route.endswith("/issues"):
                return ok(
                    [
                        {
                            "number": n,
                            "title": f"Issue {n}",
                            "html_url": f"https://example.test/issues/{n}",
                            "body": "",
                            "state": "open",
                            "labels": [{"name": "automated-ready", "node_id": "L1"}],
                            "user": {"login": "tester", "type": "User"},
                            "created_at": "2026-01-01T00:00:00Z",
                            "updated_at": "2026-01-01T00:00:00Z",
                        }
                        for n in (887, 888)
                    ]
                )
            assert request.route.endswith(("/pulls", "/labels")), request
            return ok([])
        document = request.document
        if "blockedBy" in document:
            return graphql_ok(
                {
                    "repository": {
                        "i_887": {"number": 887, "blockedBy": blocked_by},
                        "i_888": {"number": 888, "blockedBy": blocked_by},
                    }
                }
            )
        if "issues(" in document:
            return connection_page("issues", ready_issues)
        if "pullRequests(" in document:
            return connection_page("pullRequests", [])
        return graphql_failure("Could not resolve to a node")

    transport = FakeAdapter("http", handler=handler)

    config = OrchestratorConfig(devin=DevinConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh, http, _ = make_github(tmp_path, http=transport)
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.status()

    assert result.ok is True
    assert result.data["available_issue_count"] == 0
    blocked_by_issue = {b["issue"]: b["blockers"] for b in result.data["blocked"]}
    assert blocked_by_issue == {887: [886], 888: [886]}
    summaries = {s["number"]: s["dependencies"] for s in result.data["issues"]}
    assert summaries[887] == {"declared": [886], "open": [886]}
    assert summaries[888] == {"declared": [886], "open": [886]}

    requests = http.api_requests
    dependency_queries = [
        r for r in requests if isinstance(r, GraphQLRequest) and "blockedBy" in r.document
    ]
    rest_dependency_calls = [
        r for r in requests if isinstance(r, RestRequest) and "dependencies/blocked_by" in r.route
    ]
    issue_view_calls = [
        r
        for r in requests
        if isinstance(r, GraphQLRequest)
        and "issue(number:$number)" in r.document.replace(" ", "")
        and graphql_variables(r)["number"] != 0
    ]

    assert len(dependency_queries) == 1
    assert len(rest_dependency_calls) == 0
    assert len(issue_view_calls) == 0


def test_status_includes_stalled_section(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta
    import os
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithStalled(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 109,
                    "title": "Test issue",
                    "url": "https://example.test/issues/109",
                    "body": "Test body",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
            ]

        def issue_list(self, labels=None, state=None):
            return self.issues

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return set()

    fake_gh = FakeGitHubWithStalled()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_file = sessions_dir / "issue-109.log"
    log_file.write_text("working on issue\n", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=25)
    timestamp = old_time.timestamp()
    os.utime(log_file, (timestamp, timestamp))

    sidecar = sessions_dir / "issue-109.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": 109,
                "branch": "agent/issue-109",
                "worktree_path": "/fake/path",
                "prompt_path": "/fake/prompt",
                "command": ["devin", "--print"],
                "pid": 99999,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_file),
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.status()

    assert "stalled" in result.data
    assert isinstance(result.data["stalled"], list)
    assert any(entry["issue"] == 109 for entry in result.data["stalled"])
    assert any(entry["pid"] == 99999 for entry in result.data["stalled"])


def test_status_stalled_section_unchanged(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta
    import os
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithStalled(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 109,
                    "title": "Test issue",
                    "url": "https://example.test/issues/109",
                    "body": "Test body",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
            ]

        def issue_list(self, labels=None, state=None):
            return self.issues

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return set()

    fake_gh = FakeGitHubWithStalled()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_file = sessions_dir / "issue-109.log"
    log_file.write_text("working on issue\n", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=25)
    timestamp = old_time.timestamp()
    os.utime(log_file, (timestamp, timestamp))

    sidecar = sessions_dir / "issue-109.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": 109,
                "branch": "agent/issue-109",
                "worktree_path": "/fake/path",
                "prompt_path": "/fake/prompt",
                "command": ["devin", "--print"],
                "pid": 99999,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_file),
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.status()

    assert "stalled" in result.data
    assert isinstance(result.data["stalled"], list)
    assert any(entry["issue"] == 109 for entry in result.data["stalled"])
    assert any(entry["pid"] == 99999 for entry in result.data["stalled"])
    for entry in result.data["stalled"]:
        assert set(entry.keys()) == {"issue", "pid", "health"}
        assert entry["health"] == "STALLED"
