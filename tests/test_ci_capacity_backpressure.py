from __future__ import annotations

from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from charlie_work.ci_headroom import ALLOCATION_EVENT_KIND
from charlie_work.config import DevinConfig, DispatchConfig, OrchestratorConfig
from charlie_work.fleet_paths import fleet_dir
from charlie_work.instrumentation import log_event, query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from charlie_work import layout
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def _target(
    repo: str,
    *,
    capacity: int,
    demand: int,
    pinned: bool = False,
) -> dict[str, Any]:
    return {
        "repo": repo,
        "capacity": capacity,
        "demand": demand,
        "running": min(capacity, demand),
        "target": min(capacity, demand),
        "pinned": pinned,
    }


def _log_allocation(targets: list[dict[str, Any]], *, budget: int = 8) -> None:
    fleet_state_path = layout.state_file_path(fleet_dir())
    log_event(
        fleet_state_path,
        ALLOCATION_EVENT_KIND,
        {
            "budget": budget,
            "budget_reason": "test",
            "targets": targets,
            "changes": [],
            "notes": [],
        },
    )


def _build_app(tmp_path: Path, ratio: float) -> OrchestratorApp:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            ci_capacity_headroom_ratio=ratio,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    return OrchestratorApp(tmp_path, paths, config, fake_gh)


def test_ci_headroom_clamps_fresh_dispatch(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=9)])
    app = _build_app(tmp_path, ratio=1.0)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom_enabled is True
    assert result.ci_headroom == 0
    assert result.dispatch_limit == 0
    assert result.clamped is True
    assert result.clamped_by == "ci_headroom"


def test_ci_headroom_clamps_to_partial_slots(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=3)])
    app = _build_app(tmp_path, ratio=1.0)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom == 2
    assert result.dispatch_limit == 2
    assert result.clamped is True


def test_ci_headroom_does_not_clamp_when_ample(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=10, demand=0)])
    app = _build_app(tmp_path, ratio=1.5)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom == 14
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_ci_headroom_event_records_clamp(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=9)])
    app = _build_app(tmp_path, ratio=1.0)

    app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    events = query_events(app.paths.state_file, kind="dispatch_backpressure")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["clamped_by"] == "ci_headroom"
    assert payload["ci_headroom"] == 0
    assert payload["ci_headroom_ratio"] == 1.0
    assert payload["requested_limit"] == 5
    assert payload["clamped_limit"] == 0


def test_ci_headroom_fails_open_with_no_allocation_data(tmp_path: Path) -> None:
    app = _build_app(tmp_path, ratio=1.5)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom_enabled is True
    assert result.ci_headroom is None
    assert result.dispatch_limit == 5
    assert result.clamped is False
    assert result.clamped_by is None


def test_ci_headroom_exempts_rework_lane(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=18)])
    app = _build_app(tmp_path, ratio=1.0)

    result = app._apply_concurrency_governor(5)

    assert result.ci_headroom_enabled is False
    assert result.ci_headroom is None
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_ci_headroom_unaffected_for_repo_absent_from_allocation_plan(tmp_path: Path) -> None:
    _log_allocation(
        [
            _target("Senkichi/job-cannon", capacity=5, demand=18),
            _target("Senkichi/swole", capacity=2, demand=6),
        ]
    )
    app = _build_app(tmp_path, ratio=1.0)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom_enabled is True
    assert result.ci_headroom is None
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_ci_headroom_off_by_default(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=18)])
    app = _build_app(tmp_path, ratio=0.0)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom_enabled is False
    assert result.ci_headroom is None
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_ci_headroom_only_term_enabled_surfaces_in_dispatch_result(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=9)])
    app = _build_app(tmp_path, ratio=1.0)

    result = app.dispatch()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["ci_headroom"] == 0
    assert result.data["ci_headroom_ratio"] == 1.0
    assert result.data["clamped_by"] == "ci_headroom"


def test_ci_headroom_floors_demand_with_live_sessions_and_open_prs(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=0)])
    app = _build_app(tmp_path, ratio=1.0)
    fake_gh = app.gh
    assert isinstance(fake_gh, FakeGitHub)
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "state": "OPEN",
        }
    ]

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom == 4
    assert result.dispatch_limit == 4
    assert result.clamped is True
    assert result.clamped_by == "ci_headroom"


def test_ci_headroom_unavailable_diagnostic_lands_in_per_repo_store(tmp_path: Path) -> None:
    app = _build_app(tmp_path, ratio=1.5)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom is None
    per_repo_events = query_events(app.paths.state_file, kind="ci_headroom_unavailable")
    assert len(per_repo_events) == 1
    assert per_repo_events[0]["repo"] == app.repo_root.name
    assert per_repo_events[0]["payload"]["reason"] == "no_data"
    fleet_state_path = layout.state_file_path(fleet_dir())
    fleet_events = query_events(fleet_state_path, kind="ci_headroom_unavailable")
    assert fleet_events == []


def test_ci_headroom_dry_run_clamps_but_suppresses_event(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=9)])
    config = OrchestratorConfig(
        dispatch=DispatchConfig(ci_capacity_headroom_ratio=1.0, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub(), dry_run=True)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom == 0
    assert result.dispatch_limit == 0
    assert result.clamped is True
    assert result.clamped_by == "ci_headroom"
    events = query_events(app.paths.state_file, kind="dispatch_backpressure")
    assert events == []


def test_ci_headroom_governor_fails_open_when_demand_is_pinned(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=0, pinned=True)])
    app = _build_app(tmp_path, ratio=1.5)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.ci_headroom_enabled is True
    assert result.ci_headroom is None
    assert result.dispatch_limit == 5
    assert result.clamped is False
    assert result.clamped_by is None


def test_ci_headroom_clamped_by_and_requested_limit_survive_two_clamps(tmp_path: Path) -> None:
    _log_allocation([_target("test-owner/test-repo", capacity=5, demand=4)])
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            ci_capacity_headroom_ratio=1.0,
            max_open_agent_prs=5,
            default_limit=5,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "state": "OPEN",
        },
        {
            "number": 457,
            "title": "Fix #124: parse",
            "headRefName": "agent/issue-124-fix-parse",
            "baseRefName": "main",
            "state": "OPEN",
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.dispatch_limit == 1
    assert result.clamped is True
    assert result.clamped_by == "ci_headroom"

    events = query_events(app.paths.state_file, kind="dispatch_backpressure")
    assert len(events) == 2
    open_pr_event, ci_headroom_event = events
    assert open_pr_event["payload"]["requested_limit"] == 5
    assert open_pr_event["payload"]["clamped_limit"] == 3
    assert ci_headroom_event["payload"]["clamped_by"] == "ci_headroom"
    assert ci_headroom_event["payload"]["requested_limit"] == 5
    assert ci_headroom_event["payload"]["clamped_limit"] == 1
