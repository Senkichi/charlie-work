from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path


from _fakes_github import FakeGitHub
from _unescalate_fixtures import _events
from charlie_work.adapters import SessionDispatchResult
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.dispatch_selection import _windowed_blocked_environment_at
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _in_window_timestamps(count: int, *, window_minutes: int = 240) -> list[str]:
    now = datetime.now(UTC)
    return [
        (now - timedelta(minutes=window_minutes - 10 - i * 5)).isoformat().replace("+00:00", "Z")
        for i in range(count)
    ]


def _rework_config() -> OrchestratorConfig:
    return OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=3, redispatch_window_minutes=240),
    )


def _rework_app(tmp_path: Path, fake_gh: FakeGitHub) -> OrchestratorApp:
    config = _rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return OrchestratorApp(tmp_path, paths, config, fake_gh)


def _write_rework_prompt(tmp_path: Path) -> None:
    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")


class _ReworkGitHub(FakeGitHub):
    def __init__(self, config: OrchestratorConfig) -> None:
        super().__init__()
        self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]


def _seed_escalated_blocked_environment(
    app: OrchestratorApp, blocked_timestamps: list[str]
) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "escalated",
            "escalation_reason": "dispatch_blocked_environment",
            "reason_class": "mechanical",
            "blocked_environment_at": list(blocked_timestamps),
        }
        save_state(app.paths.state_file, state)


def test_unescalate_clears_blocked_environment_at_and_records_it_in_event(
    tmp_path: Path,
) -> None:
    config = _rework_config()
    app = _rework_app(tmp_path, _ReworkGitHub(config))
    timestamps = _in_window_timestamps(3)
    _seed_escalated_blocked_environment(app, timestamps)

    result = app.unescalate(issue_number=123)

    assert result.ok is True
    assert result.data["changed"] is True
    state = load_state(app.paths.state_file)
    issue_entry = state["issues"]["123"]
    assert "blocked_environment_at" not in issue_entry
    assert (
        _windowed_blocked_environment_at(
            issue_entry, window_minutes=config.watchdog.redispatch_window_minutes
        )
        == []
    )
    events = _events(state, "unescalate")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["blocked_environment_at_reset"] is True
    assert payload["blocked_environment_at_prior_count"] == 3


def test_unescalate_dry_run_reports_blocked_environment_reset_without_clearing(
    tmp_path: Path,
) -> None:
    config = _rework_config()
    app = _rework_app(tmp_path, _ReworkGitHub(config))
    timestamps = _in_window_timestamps(3)
    _seed_escalated_blocked_environment(app, timestamps)

    result = app.unescalate(issue_number=123, dry_run=True)

    assert result.ok is True
    assert result.data["changed"] is False
    assert result.data["blocked_environment_at_reset"] is True
    assert result.data["blocked_environment_at_prior_count"] == 3
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["blocked_environment_at"] == timestamps


def test_unescalate_buys_fresh_rework_dispatch_after_blocked_environment_release(
    tmp_path: Path, fake_host
) -> None:
    config = _rework_config()
    fake_gh = _ReworkGitHub(config)
    app = _rework_app(tmp_path, fake_gh)
    _seed_escalated_blocked_environment(app, _in_window_timestamps(3))
    _write_rework_prompt(tmp_path)

    release = app.unescalate(issue_number=123)
    assert release.ok and release.data["changed"]

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"]["status"] = "rework_requested"
        save_state(app.paths.state_file, state)

    dispatch_calls: list[int] = []

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        dispatch_calls.extend(request.issue_number for request in requests)
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
                command=(sys.executable,),
                pid=4321,
                process_start_time=1.0,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()

    assert dispatch_calls == [123]
    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"
    assert state["issues"]["123"].get("escalation_reason") != "dispatch_blocked_environment"
    assert "blocked_environment_at" not in state["issues"]["123"]


def test_positive_control_stale_blocked_environment_at_still_escalates_without_release(
    tmp_path: Path, fake_host
) -> None:
    config = _rework_config()
    fake_gh = _ReworkGitHub(config)
    app = _rework_app(tmp_path, fake_gh)
    _write_rework_prompt(tmp_path)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "blocked_environment_at": _in_window_timestamps(3),
        }
        save_state(app.paths.state_file, state)

    dispatch_calls: list[int] = []

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        dispatch_calls.extend(request.issue_number for request in requests)
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
                command=(sys.executable,),
                pid=4321,
                process_start_time=1.0,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()

    assert dispatch_calls == []
    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "dispatch_blocked_environment"
