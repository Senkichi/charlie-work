from __future__ import annotations

from pathlib import Path
from typing import Any

from _dispatch_fixtures import (
    _cross_repo_issue_body,
    _write_fleet_registry,
    _write_sibling_repo_file,
)
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from charlie_work.config import (
    DevinConfig,
    DispatchConfig,
    OrchestratorConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp


def test_dispatch_skips_issue_with_open_blocker(tmp_path: Path) -> None:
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

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=10)

    assert result.data["selected_count"] == 0
    assert result.data["attempted_count"] == 0

    state = load_state(paths.state_file)
    blocked_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_skip_blocked"
    ]
    assert len(blocked_events) == 1
    assert blocked_events[0]["payload"]["issue"] == 752
    assert blocked_events[0]["payload"]["blockers"] == [743]


def test_dispatch_skips_when_any_blocker_open(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithMultipleBlockers(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 752,
                    "title": "Dependent issue",
                    "url": "https://example.test/issues/752",
                    "body": "Blocked by #743, #744",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
                {
                    "number": 743,
                    "title": "Blocker issue 1",
                    "url": "https://example.test/issues/743",
                    "body": "Foundation work",
                    "labels": [],
                    "state": "CLOSED",
                },
                {
                    "number": 744,
                    "title": "Blocker issue 2",
                    "url": "https://example.test/issues/744",
                    "body": "More foundation work",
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
            return {744}

    fake_gh = FakeGitHubWithMultipleBlockers()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=10)

    assert result.data["selected_count"] == 0

    state = load_state(paths.state_file)
    blocked_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_skip_blocked"
    ]
    assert len(blocked_events) == 1
    assert blocked_events[0]["payload"]["issue"] == 752
    assert set(blocked_events[0]["payload"]["blockers"]) == {743, 744}


def test_dispatch_proceeds_when_blocker_closed(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithClosedBlocker(FakeGitHub):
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
                    "state": "CLOSED",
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
            return set()

    fake_gh = FakeGitHubWithClosedBlocker()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=10)

    assert result.data["selected_count"] == 1
    assert result.data["attempted_count"] == 1

    state = load_state(paths.state_file)
    blocked_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_skip_blocked"
    ]
    assert len(blocked_events) == 0


def test_dispatch_handles_cyclic_dependency_declaration(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 100,
            "title": "issue-a",
            "url": "https://github.com/test/repo/issues/100",
            "body": "Blocked by #200",
            "labels": [{"name": "automated-ready"}],
            "assignees": [],
            "author": {"login": "test"},
            "createdAt": "2026-07-01T00:00:00Z",
            "updatedAt": "2026-07-01T00:00:00Z",
            "state": "OPEN",
        },
        {
            "number": 200,
            "title": "issue-b",
            "url": "https://github.com/test/repo/issues/200",
            "body": "Blocked by #100",
            "labels": [{"name": "automated-ready"}],
            "assignees": [],
            "author": {"login": "test"},
            "createdAt": "2026-07-02T00:00:00Z",
            "updatedAt": "2026-07-02T00:00:00Z",
            "state": "OPEN",
        },
        {
            "number": 300,
            "title": "issue-c",
            "url": "https://github.com/test/repo/issues/300",
            "body": "Independent issue",
            "labels": [{"name": "automated-ready"}],
            "assignees": [],
            "author": {"login": "test"},
            "createdAt": "2026-07-03T00:00:00Z",
            "updatedAt": "2026-07-03T00:00:00Z",
            "state": "OPEN",
        },
    ]

    def mock_issue_list(labels=None, state=None):
        if labels and "automated-ready" in labels:
            return fake_gh.issues
        return []

    fake_gh.issue_list = mock_issue_list

    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=2)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    selected_numbers = [s["issue_number"] for s in result.data["sessions"]]
    assert selected_numbers == [300]


def test_dispatch_handles_missing_created_at(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 100,
            "title": "old-issue",
            "url": "https://github.com/test/repo/issues/100",
            "body": "Old issue",
            "labels": [{"name": "automated-ready"}],
            "assignees": [],
            "author": {"login": "test"},
            "createdAt": "2026-07-01T00:00:00Z",
            "updatedAt": "2026-07-01T00:00:00Z",
            "state": "OPEN",
        },
        {
            "number": 200,
            "title": "new-issue",
            "url": "https://github.com/test/repo/issues/200",
            "body": "New issue",
            "labels": [{"name": "automated-ready"}],
            "assignees": [],
            "author": {"login": "test"},
            "createdAt": "2026-07-06T00:00:00Z",
            "updatedAt": "2026-07-06T00:00:00Z",
            "state": "OPEN",
        },
        {
            "number": 300,
            "title": "missing-date",
            "url": "https://github.com/test/repo/issues/300",
            "body": "Issue without createdAt",
            "labels": [{"name": "automated-ready"}],
            "assignees": [],
            "author": {"login": "test"},
            "updatedAt": "2026-07-03T00:00:00Z",
            "state": "OPEN",
        },
    ]

    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=3)

    assert result.ok is True
    assert result.data["selected_count"] == 3
    selected_numbers = [s["issue_number"] for s in result.data["sessions"]]
    assert selected_numbers == [100, 200, 300]


def test_dispatch_handles_self_reference_blocker(tmp_path: Path) -> None:
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithSelfRef(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 123,
                    "title": "Self-referencing issue",
                    "url": "https://example.test/issues/123",
                    "body": "Blocked by #123",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
            ]

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return {123}

    fake_gh = FakeGitHubWithSelfRef()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    with patch("logging.Logger.warning") as mock_warning:
        app.gh.prs[0]["state"] = "CLOSED"
        result = app.dispatch(limit=10)

        assert result.data["selected_count"] == 1

        assert any(
            "self-referencing" in str(call.args[0]).lower() for call in mock_warning.call_args_list
        ), "Expected warning about self-referencing blocker"

    state = load_state(paths.state_file)
    blocked_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_skip_blocked"
    ]
    assert len(blocked_events) == 0


def test_dispatch_skips_prose_only_deps_labeled_issues(tmp_path: Path) -> None:
    class ProseOnlyDepsGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 908,
                    "title": "Issue with prose-only deps",
                    "url": "https://example.test/issues/908",
                    "body": "Do not dispatch before P2-T2/P2-T3 have landed.",
                    "labels": [{"name": "automated-ready"}, {"name": "agent:prose-only-deps"}],
                },
                {
                    "number": 910,
                    "title": "Normal issue",
                    "url": "https://example.test/issues/910",
                    "body": "Just a normal issue",
                    "labels": [{"name": "automated-ready"}],
                },
            ]

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = ProseOnlyDepsGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=10)

    assert result.data["selected_count"] == 1
    assert result.data["attempted_count"] == 1
    assert result.data["sessions"][0]["issue_number"] == 910


def test_dispatch_reachability_blocker_lookups_are_batched(tmp_path: Path) -> None:
    config = OrchestratorConfig(devin=DevinConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    ready_issues = [
        {
            "number": 11,
            "title": "t",
            "url": "https://example.test/issues/11",
            "body": "Blocked by #1",
            "labels": [{"name": "automated-ready"}],
            "state": "OPEN",
        },
        {
            "number": 12,
            "title": "t",
            "url": "https://example.test/issues/12",
            "body": "Blocked by #1",
            "labels": [{"name": "automated-ready"}],
            "state": "OPEN",
        },
        {
            "number": 13,
            "title": "t",
            "url": "https://example.test/issues/13",
            "body": "Blocked by #2",
            "labels": [{"name": "automated-ready"}],
            "state": "OPEN",
        },
    ]
    blocker_issues = [
        {
            "number": 1,
            "title": "b",
            "url": "https://example.test/issues/1",
            "body": "",
            "labels": [],
            "state": "OPEN",
        },
        {
            "number": 2,
            "title": "b",
            "url": "https://example.test/issues/2",
            "body": "",
            "labels": [],
            "state": "OPEN",
        },
    ]

    class FakeGitHubBatched(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = ready_issues + blocker_issues
            self._list_cache: dict[tuple[str, Any], Any] = {}
            self.issue_dependencies_calls: list[list[int]] = []
            self.dependency_run_calls = 0

        def issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]:
            self.issue_dependencies_calls.append(list(issue_numbers))
            for n in issue_numbers:
                self._list_cache[("issue_dependencies", n)] = []
            return {n: [] for n in issue_numbers}

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return {n for n in issue_numbers if n in {1, 2}}

        def run(self, args, *, json_output=False, allow_failure=False):
            joined = " ".join(args)
            if "dependencies" in joined:
                self.dependency_run_calls += 1
                return [] if json_output else ""
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubBatched()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    result = app.dispatch()

    assert result.ok
    assert len(fake_gh.issue_dependencies_calls) >= 1
    fetched = set(fake_gh.issue_dependencies_calls[0])
    assert {11, 12, 13}.issubset(fetched)
    assert fake_gh.dependency_run_calls == 0


def test_dispatch_cross_repo_gate_escalates_when_all_paths_absent(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    fake_gh.issues[0]["body"] = _cross_repo_issue_body()
    sibling_root = tmp_path.parent / "sibling-ci-runners"
    _write_sibling_repo_file(sibling_root, "src/ci_fleet/suite_coverage.py")
    _write_fleet_registry(
        tmp_path / "fleet",
        {"owner/ci-runners": {"repo_root": str(sibling_root)}},
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert 123 in result.data["cross_repo_escalated_issue_numbers"]
    assert result.data["dispatch_results"] == []

    assert (123, config.labels.operator_queue) in fake_gh.labels_added

    state = load_state(paths.state_file)
    escalated_events = [e for e in state["events"] if e["kind"] == "dispatch_cross_repo_escalated"]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["issue_number"] == 123
    assert "cross_repo_target" in escalated_events[0]["payload"]["reason"]
    payload = escalated_events[0]["payload"]
    assert isinstance(payload["neutral_paths"], list)
    assert isinstance(payload["missing_paths"], list)
    assert payload["neutral_paths"] == []
    assert payload["missing_paths"]
    assert payload["found_in_repo"] == "ci-runners"

    assert state["issues"]["123"]["status"] == "escalated"


def test_dispatch_cross_repo_override_label_skips_both_gates(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    fake_gh.issues[0]["body"] = _cross_repo_issue_body()
    fake_gh.issues[0]["labels"].append({"name": config.labels.cross_repo_override})
    sibling_root = tmp_path.parent / "sibling-ci-runners"
    _write_sibling_repo_file(sibling_root, "src/ci_fleet/suite_coverage.py")
    _write_fleet_registry(
        tmp_path / "fleet",
        {"owner/ci-runners": {"repo_root": str(sibling_root)}},
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["cross_repo_escalated_issue_numbers"] == []

    assert (123, config.labels.operator_queue) not in fake_gh.labels_added

    state = load_state(paths.state_file)
    overridden_events = [
        e for e in state["events"] if e["kind"] == "dispatch_cross_repo_gate_overridden"
    ]
    assert len(overridden_events) == 1
    assert overridden_events[0]["payload"]["issue_number"] == 123
    escalated_events = [e for e in state["events"] if e["kind"] == "dispatch_cross_repo_escalated"]
    assert escalated_events == []
