from __future__ import annotations

import sys
from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.host.fakes import FakeSessionCounter
from charlie_work.config import (
    DevinConfig,
    DispatchConfig,
    FleetConfig,
    OrchestratorConfig,
    WorkerRoleConfig,
)
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_concurrency_governor_zero_rework_is_self_explaining(
    tmp_path: Path, monkeypatch, fake_host
) -> None:
    fake_host(sessions=FakeSessionCounter(workers=1))

    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_concurrent_sessions=1, default_limit=5),
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkSaturatedGitHub(FakeGitHub):
        def __init__(self, count: int, base_number: int = 301) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": base_number + i,
                    "title": f"Rework {i}",
                    "url": f"https://example.test/issues/{base_number + i}",
                    "body": "rework issue",
                    "labels": [{"name": "agent:needs-rework"}],
                    "state": "OPEN",
                }
                for i in range(count)
            ]
            self.prs = [
                {
                    "number": 500 + i,
                    "title": f"Fix #{base_number + i}",
                    "url": f"https://example.test/pull/{500 + i}",
                    "headRefName": f"agent/issue-{base_number + i}",
                    "baseRefName": "main",
                    "headRefOid": f"sha-{base_number + i}",
                    "mergeStateStatus": "CLEAN",
                    "body": f"Closes #{base_number + i}",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
                for i in range(count)
            ]

    def _seed_rework_state(state_file, numbers):
        from charlie_work.state import save_state

        save_state(
            state_file,
            {
                "issues": {str(n): {"status": "rework_requested"} for n in numbers},
                "prs": {},
                "events": [],
                "generated_at": "2024-01-01T00:00:00Z",
            },
        )

    def _create_rework_prompts(tmp, pr_numbers):
        for pr_num in pr_numbers:
            pr_dir = tmp / ".var" / "charlie-work" / "prs" / f"pr-{pr_num}"
            pr_dir.mkdir(parents=True, exist_ok=True)
            (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    numbers_8 = list(range(301, 309))
    pr_numbers_8 = list(range(500, 508))
    fake_gh = ReworkSaturatedGitHub(8)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _seed_rework_state(paths.state_file, numbers_8)

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["concurrency_limit"] == 1
    assert result.data["live_session_count"] == 1
    assert result.data["available_slots"] == 0

    assert result.data["deferred_by_concurrency"] == [301, 302, 303, 304, 305]
    assert result.data["deferred_by_concurrency_count"] == 8
    assert sorted(result.data["failures"].keys()) == [
        301,
        302,
        303,
        304,
        305,
        306,
        307,
        308,
    ]

    events = query_events(paths.state_file, kind="dispatch_rework")
    assert len(events) == 0

    empty_gh = ReworkSaturatedGitHub(0)
    empty_app = OrchestratorApp(tmp_path, paths, config, empty_gh)
    _seed_rework_state(paths.state_file, [])
    empty_result = empty_app.dispatch_rework()
    assert empty_result.data["selected_count"] == 0
    assert empty_result.data["deferred_by_concurrency_count"] == 0
    assert empty_result.data["deferred_by_concurrency"] == []
    assert (
        empty_result.data["deferred_by_concurrency_count"]
        != result.data["deferred_by_concurrency_count"]
    )

    partial_config = OrchestratorConfig(
        dispatch=DispatchConfig(
            max_concurrent_sessions=2,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    partial_paths = runtime_paths(tmp_path / "partial", partial_config.runtime.state_dir)
    partial_gh = ReworkSaturatedGitHub(8)
    partial_app = OrchestratorApp(tmp_path / "partial", partial_paths, partial_config, partial_gh)
    _seed_rework_state(partial_paths.state_file, numbers_8)
    _create_rework_prompts(tmp_path / "partial", pr_numbers_8)

    fake_host(
        sessions=FakeSessionCounter(
            workers=0,
        )
    )
    partial_result = partial_app.dispatch_rework()

    assert partial_result.ok is True
    assert partial_result.data["selected_count"] == 2
    assert partial_result.data["concurrency_limit"] == 2
    assert partial_result.data["live_session_count"] == 0
    assert partial_result.data["available_slots"] == 2
    assert partial_result.data["deferred_by_concurrency"] == [303, 304, 305, 306, 307]
    assert partial_result.data["deferred_by_concurrency_count"] == 6
    assert sorted(partial_result.data["failures"].keys()) == [
        303,
        304,
        305,
        306,
        307,
        308,
    ]

    partial_events = query_events(partial_paths.state_file, kind="dispatch_rework")
    assert len(partial_events) == 1
    partial_payload = partial_events[0]["payload"]
    assert partial_payload["deferred_by_concurrency"] == [303, 304, 305, 306, 307]
    assert partial_payload["deferred_by_concurrency_count"] == 6
    assert partial_payload["concurrency_governor"] == {
        "clamped": True,
        "dispatch_limit": 2,
        "concurrency_limit": 2,
        "live_session_count": 0,
        "available_slots": 2,
        "clamped_by": "max_concurrent",
    }

    issues_tmp_path = tmp_path / "issues_path"
    issues_paths = runtime_paths(issues_tmp_path, config.runtime.state_dir)
    issues_numbers_7 = list(range(401, 408))
    issues_pr_numbers_7 = list(range(600, 607))
    issues_gh = ReworkSaturatedGitHub(7, base_number=401)
    issues_app = OrchestratorApp(issues_tmp_path, issues_paths, config, issues_gh)
    _seed_rework_state(issues_paths.state_file, issues_numbers_7)
    _create_rework_prompts(issues_tmp_path, issues_pr_numbers_7)
    fake_host(sessions=FakeSessionCounter(workers=1))

    issues_result = issues_app.dispatch_rework(only_issues="401,402,403,404,405,406,407")

    assert issues_result.ok is True
    assert issues_result.data["selected_count"] == 0
    assert issues_result.data["deferred_by_concurrency"] == [401, 402, 403, 404, 405]
    assert issues_result.data["deferred_by_concurrency_count"] == 7
    assert sorted(issues_result.data["failures"].keys()) == [
        401,
        402,
        403,
        404,
        405,
        406,
        407,
    ]


def test_concurrency_governor_zero_dispatch_is_self_explaining_in_dispatch_event(
    tmp_path: Path, monkeypatch, fake_host
) -> None:
    fake_host(sessions=FakeSessionCounter(workers=1))

    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            max_concurrent_sessions=1,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class SaturatedGitHub(FakeGitHub):
        def __init__(self, count: int) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 201 + i,
                    "title": f"Fix {i}",
                    "url": f"https://example.test/issues/{201 + i}",
                    "body": "backlog issue",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                }
                for i in range(count)
            ]
            self.prs = []

    fake_gh = SaturatedGitHub(8)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["concurrency_limit"] == 1
    assert result.data["live_session_count"] == 1
    assert result.data["available_slots"] == 0

    assert result.data["deferred_by_concurrency"] == [201, 202, 203, 204, 205]
    assert result.data["deferred_by_concurrency_count"] == 8
    assert sorted(result.data["failures"].keys()) == [201, 202, 203, 204, 205, 206, 207, 208]

    events = query_events(paths.state_file, kind="dispatch")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["deferred_by_concurrency"] == [201, 202, 203, 204, 205]
    assert payload["deferred_by_concurrency_count"] == 8
    assert payload["concurrency_governor"] == {
        "clamped": True,
        "dispatch_limit": 0,
        "concurrency_limit": 1,
        "live_session_count": 1,
        "available_slots": 0,
        "clamped_by": "max_concurrent",
    }

    empty_gh = SaturatedGitHub(0)
    empty_app = OrchestratorApp(tmp_path, paths, config, empty_gh)
    empty_result = empty_app.dispatch()
    assert empty_result.data["selected_count"] == 0
    empty_events = query_events(paths.state_file, kind="dispatch")
    empty_payload = empty_events[-1]["payload"]
    assert empty_payload["concurrency_governor"] == {
        "clamped": False,
        "dispatch_limit": 5,
    }
    assert empty_payload["deferred_by_concurrency_count"] == 0
    assert empty_payload["deferred_by_concurrency"] == []
    assert empty_payload["concurrency_governor"] != payload["concurrency_governor"]
    assert (
        empty_payload["deferred_by_concurrency_count"] != payload["deferred_by_concurrency_count"]
    )

    fake_host(sessions=FakeSessionCounter(workers=1, fleet_workers=(3, [])))

    fleet_config = OrchestratorConfig(
        fleet=FleetConfig(global_max_concurrent_sessions=3),
        dispatch=DispatchConfig(
            max_concurrent_sessions=2,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    fleet_gh = SaturatedGitHub(3)
    fleet_app = OrchestratorApp(
        tmp_path,
        paths,
        fleet_config,
        fleet_gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )
    fleet_result = fleet_app.dispatch()

    assert fleet_result.ok is True
    assert fleet_result.data["selected_count"] == 0
    assert fleet_result.data["available_slots"] == 1
    assert fleet_result.data["fleet_concurrency_limit"] == 3
    assert fleet_result.data["fleet_live_session_count"] == 3

    fleet_events = query_events(paths.state_file, kind="dispatch")
    fleet_payload = fleet_events[-1]["payload"]
    assert fleet_payload["concurrency_governor"] == {
        "clamped": True,
        "dispatch_limit": 0,
        "concurrency_limit": 2,
        "live_session_count": 1,
        "available_slots": 1,
        "fleet_concurrency_limit": 3,
        "fleet_live_session_count": 3,
        "clamped_by": "fleet_max",
    }

    issues_tmp_path = tmp_path / "issues_path"
    issues_paths = runtime_paths(issues_tmp_path, config.runtime.state_dir)
    issues_gh = SaturatedGitHub(7)
    issues_app = OrchestratorApp(issues_tmp_path, issues_paths, config, issues_gh)
    fake_host(sessions=FakeSessionCounter(workers=1, fleet_workers=(3, [])))

    issues_result = issues_app.dispatch(only_issues="201,202,203,204,205,206,207")

    assert issues_result.ok is True
    assert issues_result.data["selected_count"] == 0
    assert issues_result.data["deferred_by_concurrency"] == [201, 202, 203, 204, 205]
    assert issues_result.data["deferred_by_concurrency_count"] == 7
    assert sorted(issues_result.data["failures"].keys()) == [
        201,
        202,
        203,
        204,
        205,
        206,
        207,
    ]

    issues_events = query_events(issues_paths.state_file, kind="dispatch")
    issues_payload = issues_events[-1]["payload"]
    assert issues_payload["deferred_by_concurrency"] == [201, 202, 203, 204, 205]
    assert issues_payload["deferred_by_concurrency_count"] == 7


def test_concurrency_governor_zero_rework_dry_run_automatic_path(
    tmp_path: Path, monkeypatch, fake_host
) -> None:
    fake_host(sessions=FakeSessionCounter(workers=1))

    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_concurrent_sessions=1, default_limit=5),
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkSaturatedGitHub(FakeGitHub):
        def __init__(self, count: int, base_number: int = 301) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": base_number + i,
                    "title": f"Rework {i}",
                    "url": f"https://example.test/issues/{base_number + i}",
                    "body": "rework issue",
                    "labels": [{"name": "agent:needs-rework"}],
                    "state": "OPEN",
                }
                for i in range(count)
            ]
            self.prs = [
                {
                    "number": 500 + i,
                    "title": f"Fix #{base_number + i}",
                    "url": f"https://example.test/pull/{500 + i}",
                    "headRefName": f"agent/issue-{base_number + i}",
                    "baseRefName": "main",
                    "headRefOid": f"sha-{base_number + i}",
                    "mergeStateStatus": "CLEAN",
                    "body": f"Closes #{base_number + i}",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
                for i in range(count)
            ]

    def _seed_rework_state(state_file, numbers):
        from charlie_work.state import save_state

        save_state(
            state_file,
            {
                "issues": {str(n): {"status": "rework_requested"} for n in numbers},
                "prs": {},
                "events": [],
                "generated_at": "2024-01-01T00:00:00Z",
            },
        )

    numbers_8 = list(range(301, 309))
    fake_gh = ReworkSaturatedGitHub(8)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _seed_rework_state(paths.state_file, numbers_8)

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["concurrency_limit"] == 1
    assert result.data["live_session_count"] == 1
    assert result.data["available_slots"] == 0
    assert result.data["deferred_by_concurrency"] == [301, 302, 303, 304, 305]
    assert result.data["deferred_by_concurrency_count"] == 8
    assert sorted(result.data["failures"].keys()) == [
        301,
        302,
        303,
        304,
        305,
        306,
        307,
        308,
    ]
    events = query_events(paths.state_file, kind="dispatch_rework")
    assert len(events) == 0
    with state_lock(paths.state_file):
        post_state = load_state(paths.state_file)
    assert all(
        entry.get("status") == "rework_requested"
        for entry in post_state.get("issues", {}).values()
        if isinstance(entry, dict)
    )

    issues_tmp_path = tmp_path / "issues_dry"
    issues_paths = runtime_paths(issues_tmp_path, config.runtime.state_dir)
    issues_numbers_7 = list(range(401, 408))
    issues_gh = ReworkSaturatedGitHub(7, base_number=401)
    issues_app = OrchestratorApp(issues_tmp_path, issues_paths, config, issues_gh, dry_run=True)
    _seed_rework_state(issues_paths.state_file, issues_numbers_7)

    issues_result = issues_app.dispatch_rework(only_issues="401,402,403,404,405,406,407")

    assert issues_result.ok is True
    assert issues_result.data["selected_count"] == 0
    assert issues_result.data["deferred_by_concurrency"] == [401, 402, 403, 404, 405]
    assert issues_result.data["deferred_by_concurrency_count"] == 7
    assert sorted(issues_result.data["failures"].keys()) == [
        401,
        402,
        403,
        404,
        405,
        406,
        407,
    ]
    issues_events = query_events(issues_paths.state_file, kind="dispatch_rework")
    assert len(issues_events) == 0
