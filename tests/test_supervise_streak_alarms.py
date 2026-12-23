from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from _supervise_fixtures import (
    _make_fake_runner,
    no_fleet_live_sessions as no_fleet_live_sessions,
)
from charlie_work import layout
from charlie_work.instrumentation import query_events
from charlie_work.subprocess_runner import RunResult
from charlie_work.supervise import (
    SelfDeployResult,
    _pending_sync_marker_path,
    _record_self_deploy_failure_streak,
    _self_deploy_failure_counter_path,
    _self_deploy_state_path,
    _zero_pass_streak_counter_path,
    record_zero_pass_streak,
    self_deploy,
)


def _fake_pull_failure_runner() -> Callable[..., RunResult]:
    runner, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(
                returncode=1,
                stdout="",
                stderr="fatal: unable to access remote",
                error="command exited 1",
            ),
        ]
    )
    return runner


def test_self_deploy_failure_streak_fires_alarm_once_at_threshold(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    counter_path = _self_deploy_failure_counter_path(tmp_path)

    self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=3)
    self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=3)
    assert query_events(state_path, kind="self_deploy_alarm") == []

    self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=3)
    alarms = query_events(state_path, kind="self_deploy_alarm")
    assert len(alarms) == 1
    assert alarms[0]["payload"]["consecutive_failures"] == 3
    assert alarms[0]["level"] == "error"

    self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=3)
    assert len(query_events(state_path, kind="self_deploy_alarm")) == 1

    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 4

    success_runner, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "Already up to date.\n", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )
    self_deploy(tmp_path, run_command=success_runner, failure_alarm_threshold=3)
    counter_after_success = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter_after_success["consecutive_failures"] == 0

    self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=3)
    self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=3)
    assert len(query_events(state_path, kind="self_deploy_alarm")) == 1


def _deferred_result() -> SelfDeployResult:
    return SelfDeployResult(
        ok=True,
        pulled=True,
        changed=True,
        synced=False,
        message="sync deferred: 1 runner active",
        deferred=True,
    )


def _failed_result() -> SelfDeployResult:
    return SelfDeployResult(
        ok=False, pulled=False, changed=False, synced=False, error="uv sync failed"
    )


def _synced_result() -> SelfDeployResult:
    return SelfDeployResult(
        ok=True, pulled=True, changed=True, synced=True, message="updated and synced: abc123"
    )


def test_self_deploy_deferred_sync_does_not_reset_failure_streak(tmp_path: Path) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    counter_path = _self_deploy_failure_counter_path(tmp_path)

    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 2
    assert query_events(state_path, kind="self_deploy_alarm") == []

    _record_self_deploy_failure_streak(tmp_path, _deferred_result(), threshold=3)
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 2, (
        "a deferred sync (ok=True, synced=False) must leave the streak "
        "unchanged, not reset it to 0"
    )
    assert query_events(state_path, kind="self_deploy_alarm") == []

    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 3
    alarms = query_events(state_path, kind="self_deploy_alarm")
    assert len(alarms) == 1
    assert alarms[0]["payload"]["consecutive_failures"] == 3


def test_self_deploy_pure_deferral_run_never_alarms_or_resets(tmp_path: Path) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    counter_path = _self_deploy_failure_counter_path(tmp_path)

    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 2

    for _ in range(50):
        _record_self_deploy_failure_streak(tmp_path, _deferred_result(), threshold=3)

    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 2
    assert query_events(state_path, kind="self_deploy_alarm") == []


def test_self_deploy_genuine_sync_resets_failure_streak(tmp_path: Path) -> None:
    counter_path = _self_deploy_failure_counter_path(tmp_path)

    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    _record_self_deploy_failure_streak(tmp_path, _failed_result(), threshold=3)
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 2

    _record_self_deploy_failure_streak(tmp_path, _synced_result(), threshold=3)
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 0


def test_self_deploy_streak_survives_a_real_deferral_end_to_end(
    tmp_path: Path, monkeypatch: Any
) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    counter_path = _self_deploy_failure_counter_path(tmp_path)
    live_counts = iter([0, 0, 2, 0])

    def _fake_count(_fleet_dir_override: str | None) -> tuple[int, list[str]]:
        return next(live_counts), []

    monkeypatch.setattr("charlie_work.fleet_registry.count_fleet_live_sessions", _fake_count)

    runner1, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
            RunResult(0, "", ""),
            RunResult(1, "", "uv sync failed: resolution error"),
        ]
    )
    result1 = self_deploy(tmp_path, run_command=runner1, failure_alarm_threshold=3)
    assert result1.ok is False
    assert result1.deferred is False
    assert json.loads(counter_path.read_text(encoding="utf-8"))["consecutive_failures"] == 1
    assert _pending_sync_marker_path(layout.default_state_root(tmp_path)).exists()

    runner2, _ = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", "uv sync failed: resolution error"),
        ]
    )
    result2 = self_deploy(tmp_path, run_command=runner2, failure_alarm_threshold=3)
    assert result2.ok is False
    assert result2.deferred is False
    assert json.loads(counter_path.read_text(encoding="utf-8"))["consecutive_failures"] == 2
    assert query_events(state_path, kind="self_deploy_alarm") == []

    runner3, _ = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
        ]
    )
    result3 = self_deploy(tmp_path, run_command=runner3, failure_alarm_threshold=3)
    assert result3.ok is True
    assert result3.deferred is True
    assert json.loads(counter_path.read_text(encoding="utf-8"))["consecutive_failures"] == 2, (
        "a real deferral through the public entry point must not reset or increment the streak"
    )
    assert query_events(state_path, kind="self_deploy_alarm") == []

    runner4, _ = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", "uv sync failed: resolution error"),
        ]
    )
    result4 = self_deploy(tmp_path, run_command=runner4, failure_alarm_threshold=3)
    assert result4.ok is False
    assert json.loads(counter_path.read_text(encoding="utf-8"))["consecutive_failures"] == 3
    alarms = query_events(state_path, kind="self_deploy_alarm")
    assert len(alarms) == 1
    assert alarms[0]["payload"]["consecutive_failures"] == 3


def test_record_self_deploy_failure_streak_creates_state_dir_when_absent(
    tmp_path: Path,
) -> None:
    counter_path = _self_deploy_failure_counter_path(tmp_path)
    assert not counter_path.parent.exists()

    failure = SelfDeployResult(ok=False, pulled=False, changed=False, synced=False, error="boom")
    _record_self_deploy_failure_streak(tmp_path, failure, threshold=3)

    assert counter_path.exists()
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_failures"] == 1


def test_self_deploy_failure_alarm_threshold_zero_disables(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    for _ in range(5):
        self_deploy(tmp_path, run_command=_fake_pull_failure_runner(), failure_alarm_threshold=0)
    assert query_events(state_path, kind="self_deploy_alarm") == []


def test_zero_pass_streak_fires_alarm_once_at_threshold(tmp_path: Path) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    counter_path = _zero_pass_streak_counter_path(tmp_path)

    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)
    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)
    assert query_events(state_path, kind="supervisor_zero_pass_alarm") == []

    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)
    alarms = query_events(state_path, kind="supervisor_zero_pass_alarm")
    assert len(alarms) == 1
    assert alarms[0]["payload"]["consecutive_zero_pass_cycles"] == 3
    assert alarms[0]["payload"]["threshold"] == 3
    assert alarms[0]["level"] == "error"

    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)
    assert len(query_events(state_path, kind="supervisor_zero_pass_alarm")) == 1

    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_zero_pass_cycles"] == 4

    record_zero_pass_streak(tmp_path, repo_passes=2, repos_configured=True, threshold=3)
    counter_after_reset = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter_after_reset["consecutive_zero_pass_cycles"] == 0

    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)
    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)
    assert len(query_events(state_path, kind="supervisor_zero_pass_alarm")) == 1


def test_zero_pass_streak_never_fires_when_repos_not_configured(tmp_path: Path) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    counter_path = _zero_pass_streak_counter_path(tmp_path)

    for _ in range(10):
        record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=False, threshold=3)

    assert query_events(state_path, kind="supervisor_zero_pass_alarm") == []
    assert not counter_path.exists()


def test_zero_pass_streak_never_fires_when_repo_passes_positive(tmp_path: Path) -> None:
    state_path = _self_deploy_state_path(tmp_path)

    for _ in range(10):
        record_zero_pass_streak(tmp_path, repo_passes=1, repos_configured=True, threshold=3)

    assert query_events(state_path, kind="supervisor_zero_pass_alarm") == []


def test_record_zero_pass_streak_creates_state_dir_when_absent(tmp_path: Path) -> None:
    counter_path = _zero_pass_streak_counter_path(tmp_path)
    assert not counter_path.parent.exists()

    record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=3)

    assert counter_path.exists()
    counter = json.loads(counter_path.read_text(encoding="utf-8"))
    assert counter["consecutive_zero_pass_cycles"] == 1


def test_zero_pass_alarm_threshold_zero_disables(tmp_path: Path) -> None:
    state_path = _self_deploy_state_path(tmp_path)
    for _ in range(5):
        record_zero_pass_streak(tmp_path, repo_passes=0, repos_configured=True, threshold=0)
    assert query_events(state_path, kind="supervisor_zero_pass_alarm") == []
