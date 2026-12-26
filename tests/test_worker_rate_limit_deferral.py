from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _worker_fixtures import _make_stalled_devin_session, _stale_devin_probe, _wg
from charlie_work.config import OrchestratorConfig, WatchdogConfig
from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path


def test_stalled_worker_with_rate_limit_signature_is_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    issue_number = 247
    log_text = (
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n"
    )
    sessions_dir, state_file, log_path = _make_stalled_devin_session(
        tmp_path, issue_number, log_text
    )

    killed = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _stale_devin_probe)

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            rate_limit_defer_enabled=True,
            rate_limit_defer_slack_minutes=2,
        )
    )

    frozen_now = datetime.now(UTC)
    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file), now=frozen_now
    )

    assert result == []
    assert killed == []

    sidecar = json.loads(
        (devin_sidecar_path(sessions_dir, issue_number)).read_text(encoding="utf-8")
    )
    assert sidecar["rate_limit_defer_until"] is not None
    defer_until = datetime.fromisoformat(sidecar["rate_limit_defer_until"].replace("Z", "+00:00"))
    margin_seconds = config.runtime.throttle_resume_margin_s
    log_mtime = datetime.fromtimestamp(log_path.stat().st_mtime, UTC)
    assert log_mtime + timedelta(minutes=10 + 2, seconds=margin_seconds) < frozen_now
    assert defer_until == frozen_now.replace(microsecond=0)

    state = json.loads(state_file.read_text(encoding="utf-8"))
    events = [e for e in state.get("events", []) if e.get("kind") == "session_rate_limit_deferred"]
    assert len(events) == 1
    assert events[0]["payload"]["issue_number"] == issue_number
    assert events[0]["payload"]["defer_until"] == sidecar["rate_limit_defer_until"]


def test_deferred_worker_log_resumes_exits_deferred_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    issue_number = 248
    log_text = (
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n"
    )
    future_defer = (datetime.now(UTC) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    sessions_dir, state_file, log_path = _make_stalled_devin_session(
        tmp_path, issue_number, log_text, rate_limit_defer_until=future_defer
    )

    log_path.write_text(log_text + "Resumed work after provider window reset\n", encoding="utf-8")
    recent_time = datetime.now(UTC) - timedelta(minutes=1)
    os.utime(log_path, (recent_time.timestamp(), recent_time.timestamp()))

    killed = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            rate_limit_defer_enabled=True,
            rate_limit_defer_slack_minutes=2,
        )
    )

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert result == []
    assert killed == []

    sidecar = json.loads(
        (devin_sidecar_path(sessions_dir, issue_number)).read_text(encoding="utf-8")
    )
    assert sidecar["rate_limit_defer_until"] is None


def test_deferred_worker_past_deadline_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    issue_number = 249
    log_text = (
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n"
    )
    frozen_now = datetime.now(UTC)
    past_defer = (frozen_now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    sessions_dir, state_file, log_path = _make_stalled_devin_session(
        tmp_path, issue_number, log_text, rate_limit_defer_until=past_defer
    )

    killed = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _stale_devin_probe)

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            rate_limit_defer_enabled=True,
            rate_limit_defer_slack_minutes=2,
        )
    )

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file), now=frozen_now
    )

    assert result == [{"issue": issue_number, "pid": 99999}]
    assert killed == [99999]

    sidecar = json.loads(
        (devin_sidecar_path(sessions_dir, issue_number)).read_text(encoding="utf-8")
    )
    assert sidecar["failure_kind"] == "rate_limited"
    assert sidecar["rate_limit_defer_until"] is not None

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state.get("throttled_until") is not None
    throttled_until = datetime.fromisoformat(state["throttled_until"].replace("Z", "+00:00"))
    margin = timedelta(seconds=config.runtime.throttle_resume_margin_s)
    log_mtime = datetime.fromtimestamp(log_path.stat().st_mtime, UTC)
    assert log_mtime + timedelta(minutes=10) + margin < frozen_now
    assert throttled_until == frozen_now.replace(microsecond=0)


def test_stalled_worker_without_rate_limit_signature_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    issue_number = 250
    log_text = "Working on task...\nLast line\n"
    sessions_dir, state_file, _ = _make_stalled_devin_session(tmp_path, issue_number, log_text)

    killed = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _stale_devin_probe)

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            rate_limit_defer_enabled=True,
            rate_limit_defer_slack_minutes=2,
        )
    )

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert result == [{"issue": issue_number, "pid": 99999}]
    assert killed == [99999]

    sidecar = json.loads(
        (devin_sidecar_path(sessions_dir, issue_number)).read_text(encoding="utf-8")
    )
    assert sidecar["failure_kind"] == "stalled"
    assert sidecar.get("rate_limit_defer_until") is None
