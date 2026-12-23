from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _worker_fixtures import _make_stalled_devin_session, _stale_devin_probe, _wg
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.claude_code import _sidecar_path as claude_sidecar_path
from charlie_work.config import (
    OrchestratorConfig,
    PostMortemConfig,
    WatchdogConfig,
)
from charlie_work.devin_shell import (
    SessionRecord,
    _sidecar_path as devin_sidecar_path,
    _write_json,
)
from charlie_work.post_mortem import ActivitySource, RealActivityProbe
from charlie_work.worker import WorkerHealth, WorkerView


def test_detect_stalled_sessions_passes_real_activity_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    issue_number = 301

    log_path = sessions_dir / f"issue-{issue_number}.claude.log"
    log_path.write_text("Working on task...\nLast line", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=30)
    os.utime(log_path, (time.time(), old_time.timestamp()))

    events_path = sessions_dir / f"issue-{issue_number}.events.jsonl"
    fresh_time = datetime.now(UTC) - timedelta(minutes=1)
    events_path.write_text(
        f'{{"type": "tool_call", "timestamp": "{fresh_time.isoformat()}"}}\n',
        encoding="utf-8",
    )
    os.utime(events_path, (time.time(), fresh_time.timestamp()))

    sidecar_path = claude_sidecar_path(sessions_dir, issue_number)
    record = ClaudeWorkerRecord(
        issue_number=issue_number,
        branch="agent/issue-301",
        worktree_path=str(tmp_path / "worktree"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("claude", "prompt.md"),
        pid=99999,
        started_at=(datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    captured: list[RealActivityProbe | None] = []

    def spy_classify(
        view: WorkerView,
        config: OrchestratorConfig,
        now: datetime,
        real_activity_probe: RealActivityProbe | None = None,
    ) -> WorkerHealth:
        captured.append(real_activity_probe)
        return WorkerHealth.HEALTHY

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.classify_worker_health", spy_classify)

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )
    result = workflow._detect_stalled_sessions(sessions_dir, config)

    assert result == []
    assert len(captured) == 1
    assert captured[0] is not None
    assert isinstance(captured[0], RealActivityProbe)
    assert captured[0].latest_source == "claude_events_jsonl"


def test_detect_and_handle_stalled_sessions_not_killed_when_real_activity_probe_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    issue_number = 302

    log_path = sessions_dir / f"issue-{issue_number}.claude.log"
    log_path.write_text("Working on task...\nLast line", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=30)
    os.utime(log_path, (time.time(), old_time.timestamp()))

    events_path = sessions_dir / f"issue-{issue_number}.events.jsonl"
    fresh_time = datetime.now(UTC) - timedelta(minutes=1)
    events_path.write_text(
        f'{{"type": "tool_call", "timestamp": "{fresh_time.isoformat()}"}}\n',
        encoding="utf-8",
    )
    os.utime(events_path, (time.time(), fresh_time.timestamp()))

    sidecar_path = claude_sidecar_path(sessions_dir, issue_number)
    record = ClaudeWorkerRecord(
        issue_number=issue_number,
        branch=f"agent/issue-{issue_number}",
        worktree_path=str(tmp_path / "worktree"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("claude", "prompt.md"),
        pid=88888,
        started_at=(datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    killed: list[int] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )
    state_file = tmp_path / "state.json"

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert result == []
    assert killed == []

    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar.get("failure_kind") is None


def test_detect_and_handle_stalled_sessions_tolerates_none_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    issue_number = 329
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / f"issue-{issue_number}.log"
    log_path.write_text("Working on task...\nLast line\n", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=30)
    os.utime(log_path, (time.time(), old_time.timestamp()))

    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    record = SessionRecord(
        issue_number=issue_number,
        branch=f"agent/issue-{issue_number}",
        worktree_path=str(tmp_path / "worktree"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("devin", "--prompt-file", str(tmp_path / "prompt.md")),
        pid=99999,
        started_at=(datetime.now(UTC) - timedelta(minutes=31)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
        last_activity_at=old_time.isoformat().replace("+00:00", "Z"),
        log_bytes=log_path.stat().st_size,
        rate_limit_defer_until=None,
    )
    _write_json(sidecar_path, record.to_dict())

    killed: list[int] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", lambda *args: None)

    state_file = tmp_path / "state.json"
    config = OrchestratorConfig()

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert result == [{"issue": issue_number, "pid": 99999}]
    assert killed == [99999]

    state = json.loads(state_file.read_text(encoding="utf-8"))
    stalled_events = [e for e in state.get("events", []) if e.get("kind") == "session_stalled"]
    assert len(stalled_events) == 1
    payload = stalled_events[0]["payload"]
    assert payload["latest_real_activity_source"] == "probe unavailable"
    assert payload["latest_real_activity_at"] is None
    assert payload["activity_sources"] == []


def _inconclusive_probe_for_signal_1(
    view: WorkerView,
    config: OrchestratorConfig,
    now: datetime,
) -> RealActivityProbe:
    return RealActivityProbe(
        sources=(
            ActivitySource(
                name="sessions.db",
                timestamp=None,
                staleness_seconds=None,
                error="message_nodes query failed (schema drift?): no such column: id",
            ),
            ActivitySource(
                name="devin_per_pid_log",
                timestamp=None,
                staleness_seconds=None,
                error="no per-PID log found",
            ),
        )
    )


def test_detect_and_handle_stalled_sessions_inconclusive_probe_deferred_then_escalated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions

    issue_number = 338
    log_text = "Working on task...\n"
    sessions_dir, state_file, _ = _make_stalled_devin_session(tmp_path, issue_number, log_text)

    killed: list[int] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    monkeypatch.setattr(
        "charlie_work.worker.real_activity_probe_for", _inconclusive_probe_for_signal_1
    )

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=1),
    )

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert result == []
    assert killed == []

    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar.get("inconclusive_probe_deferred_count") == 1
    assert sidecar.get("failure_kind") is None

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert result == [{"issue": issue_number, "pid": 99999}]
    assert killed == [99999]

    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar["failure_kind"] == "stalled"
    assert sidecar.get("inconclusive_probe_deferred_count") == 0


def test_detect_and_handle_stalled_sessions_dry_run_suppresses_kills_and_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    issue_number = 1325
    log_text = "Working on task...\nLast line\n"
    sessions_dir, state_file, _ = _make_stalled_devin_session(tmp_path, issue_number, log_text)

    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    sidecar_before = sidecar_path.read_bytes()

    killed: list[int] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(
        "charlie_work.dead_worker_sweep.effects_sessions.sweep_orphan_processes",
        lambda worktree_path: [],
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _stale_devin_probe)

    config = OrchestratorConfig()

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file, dry_run=True)
    )

    assert result == [{"issue": issue_number, "pid": 99999}]

    assert killed == []

    assert not state_file.exists()

    assert sidecar_path.read_bytes() == sidecar_before


def test_detect_and_handle_stalled_sessions_dry_run_suppresses_api_budget_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    issue_number = 1326
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / f"issue-{issue_number}.claude.log"
    log_path.write_text("Working on task...\nLast line\n", encoding="utf-8")

    sidecar_path = claude_sidecar_path(sessions_dir, issue_number, "api")
    record = ClaudeWorkerRecord(
        issue_number=issue_number,
        branch=f"agent/issue-{issue_number}",
        worktree_path=str(tmp_path / "worktree"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("claude", "prompt.md"),
        pid=88888,
        started_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
        adapter_kind="api",
        provider="example",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    sidecar_before = sidecar_path.read_bytes()

    killed: list[int] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(
        "charlie_work.dead_worker_sweep.effects_sessions.sweep_orphan_processes",
        lambda worktree_path: [],
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _stale_devin_probe)
    monkeypatch.setattr("charlie_work.worker._api_session_over_budget", lambda view, config: True)

    config = OrchestratorConfig()

    state_file = tmp_path / "state.json"
    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir,
        state_file,
        config,
        write_gate=_wg(state_file, dry_run=True),
    )

    assert result == [{"issue": issue_number, "pid": 88888}]

    assert killed == []

    assert not state_file.exists()

    assert sidecar_path.read_bytes() == sidecar_before


def test_detect_and_handle_stalled_sessions_dry_run_suppresses_rate_limit_defer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    issue_number = 1327
    log_text = (
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n"
    )
    sessions_dir, state_file, _ = _make_stalled_devin_session(tmp_path, issue_number, log_text)

    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    sidecar_before = sidecar_path.read_bytes()
    assert json.loads(sidecar_before)["rate_limit_defer_until"] is None

    killed: list[int] = []
    monkeypatch.setattr(
        "charlie_work.write_gate.kill_process_tree",
        lambda pid, start_time=None: killed.append(pid) or [pid],
    )
    monkeypatch.setattr(
        "charlie_work.dead_worker_sweep.effects_sessions.sweep_orphan_processes",
        lambda worktree_path: [],
    )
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
        sessions_dir,
        state_file,
        config,
        write_gate=_wg(state_file, dry_run=True),
        now=frozen_now,
    )

    assert result == []
    assert killed == []

    assert not state_file.exists()

    assert not (state_file.parent / "events.db").exists()

    sidecar_after = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar_after["rate_limit_defer_until"] is None

    assert sidecar_path.read_bytes() == sidecar_before


def test_detect_and_handle_stalled_sessions_emits_provider_suspended_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import workflow

    from charlie_work.dead_worker_sweep import effects_sessions
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    issue_number = 1342
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / f"issue-{issue_number}.claude.log"
    log_path.write_text(
        "Working...\n"
        "Error: suspended due to insufficient balance, please recharge your "
        "account or check your plan and billing details.\n"
        "Retrying in 60s...\n",
        encoding="utf-8",
    )

    sidecar_path = claude_sidecar_path(sessions_dir, issue_number, "api")
    record = ClaudeWorkerRecord(
        issue_number=issue_number,
        branch=f"agent/issue-{issue_number}",
        worktree_path=str(tmp_path / "worktree"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("claude", "prompt.md"),
        pid=77777,
        started_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
        adapter_kind="api",
        provider="example",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    killed: list[int] = []
    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", lambda worktree_path: [])

    alive = {"yes": True}
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: alive["yes"])
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", lambda *args: None)

    def _kill_and_flip(pid, start_time=None):
        alive["yes"] = False
        return killed.append(pid) or [pid]

    monkeypatch.setattr("charlie_work.write_gate.kill_process_tree", _kill_and_flip)

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": [], "issues": {}}), encoding="utf-8")

    result = workflow._detect_and_handle_stalled_sessions(
        sessions_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert result == [{"issue": issue_number, "pid": 77777}]
    assert killed == [77777]

    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar["failure_kind"] == "provider_suspended"

    class FakeGitHub:
        def __init__(self) -> None:
            self.issues = [
                {
                    "number": issue_number,
                    "title": "Test issue",
                    "url": "https://example.test/issues/1342",
                    "body": "Test",
                    "labels": [{"name": config.labels.in_progress}],
                }
            ]
            self.prs = []
            self.labels_added = []
            self.labels_removed = []

        def issue_list(self, labels=None, state=None):
            return self.issues

        def issue_view(self, number: int):
            for issue in self.issues:
                if issue["number"] == number:
                    return issue
            raise ValueError(f"Issue {number} not found")

        def pr_list(self):
            return self.prs

        def add_issue_label(self, number: int, label: str) -> bool:
            self.labels_added.append((number, label))
            return True

        def remove_issue_label(self, number: int, label: str) -> bool:
            self.labels_removed.append((number, label))
            return True

    fake_gh = FakeGitHub()

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir,
        state_file,
        fake_gh,
        config,
        write_gate=_wg(state_file),
    )

    assert not sidecar_path.exists(), "Sidecar must be reaped after dead-session classification"

    state = json.loads(state_file.read_text(encoding="utf-8"))
    kinds = [e.get("kind") for e in state.get("events", [])]
    assert "api_worker_provider_suspended" in kinds
    suspended_event = next(
        e for e in state["events"] if e.get("kind") == "api_worker_provider_suspended"
    )
    assert suspended_event["payload"]["issue_number"] == issue_number
    assert suspended_event["payload"]["provider"] == "example"

    assert "session_failed_escalated" in kinds
    escalated_event = next(
        e for e in state["events"] if e.get("kind") == "session_failed_escalated"
    )
    assert escalated_event["payload"]["failure_kind"] == "provider_suspended"
