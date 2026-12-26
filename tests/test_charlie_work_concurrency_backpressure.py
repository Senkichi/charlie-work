from __future__ import annotations

from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.config import (
    DevinConfig,
    DispatchConfig,
    OrchestratorConfig,
)
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_apply_concurrency_governor_helper_unlimited(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            max_concurrent_sessions=0,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5)

    assert result.clamped is False
    assert result.max_concurrent == 0
    assert result.live_count == 0
    assert result.available_slots == 5
    assert result.dispatch_limit == 5


def test_apply_concurrency_governor_helper_clamped(tmp_path: Path, monkeypatch) -> None:
    def mock_count_live(sessions_dir, state_file=None, kind=None):
        return 2

    monkeypatch.setattr("charlie_work.live_session_count.count_live_sessions", mock_count_live)

    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_concurrent_sessions=2, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5)

    assert result.clamped is True
    assert result.max_concurrent == 2
    assert result.live_count == 2
    assert result.available_slots == 0
    assert result.dispatch_limit == 0


def test_apply_concurrency_governor_helper_partial_slots(tmp_path: Path, monkeypatch) -> None:
    def mock_count_live(sessions_dir, state_file=None, kind=None):
        return 1

    monkeypatch.setattr("charlie_work.live_session_count.count_live_sessions", mock_count_live)

    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_concurrent_sessions=2, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5)

    assert result.clamped is True
    assert result.max_concurrent == 2
    assert result.live_count == 1
    assert result.available_slots == 1
    assert result.dispatch_limit == 1


def test_apply_concurrency_governor_open_pr_backpressure_clamps(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_open_agent_prs=2, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.open_pr_enabled is True
    assert result.open_pr_max == 2
    assert result.open_pr_count == 1
    assert result.dispatch_limit == 1
    assert result.clamped is True


def test_apply_concurrency_governor_open_pr_backpressure_zero_when_full(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_open_agent_prs=1, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.open_pr_count == 1
    assert result.open_pr_max == 1
    assert result.dispatch_limit == 0
    assert result.clamped is True


def test_apply_concurrency_governor_open_pr_backpressure_off_when_disabled(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            max_open_agent_prs=0,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.open_pr_enabled is False
    assert result.open_pr_max == 0
    assert result.open_pr_count == 0
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_apply_concurrency_governor_open_pr_backpressure_exempt_by_default(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            max_open_agent_prs=1,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5)

    assert result.open_pr_enabled is False
    assert result.open_pr_max == 0
    assert result.open_pr_count == 0
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_apply_concurrency_governor_open_pr_backpressure_records_event(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_open_agent_prs=1, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    events = query_events(paths.state_file, kind="dispatch_backpressure")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["open_pr_count"] == 1
    assert payload["max_open_agent_prs"] == 1
    assert payload["requested_limit"] == 5
    assert payload["clamped_limit"] == 0


def test_apply_concurrency_governor_open_pr_backpressure_no_event_when_not_clamping(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            max_open_agent_prs=10,
            default_limit=5,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    events = query_events(paths.state_file, kind="dispatch_backpressure")
    assert events == []


def test_apply_concurrency_governor_open_pr_backpressure_no_event_under_dry_run(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_open_agent_prs=1, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.clamped is True
    assert result.open_pr_count == 1
    assert result.open_pr_max == 1
    assert result.dispatch_limit == 0

    events = query_events(paths.state_file, kind="dispatch_backpressure")
    assert events == []


def test_apply_concurrency_governor_open_pr_backpressure_combined_with_sessions(
    tmp_path: Path, monkeypatch
) -> None:
    def mock_count_live(sessions_dir, state_file=None, kind=None):
        return 1

    monkeypatch.setattr("charlie_work.live_session_count.count_live_sessions", mock_count_live)

    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_concurrent_sessions=3, max_open_agent_prs=2, default_limit=5),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app._apply_concurrency_governor(5, apply_open_pr_backpressure=True)

    assert result.dispatch_limit == 1
    assert result.clamped is True
    assert result.open_pr_count == 1
