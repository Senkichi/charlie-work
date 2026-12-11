"""Supervisor launch-stall Tripwire integration rows (issue #3459).

The decision-table rows live in ``tests/test_dws_stalled_decision.py``; these
rows prove the apply shell computes the launch-window flag from the Sidecar
log's real mtime and that the dead-worker sweep owns disposition after the
Supervisor's kill.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _worker_fixtures import _wg
from charlie_work import worker as worker_module
from charlie_work.config import OrchestratorConfig, WatchdogConfig
from charlie_work.dead_worker_sweep import apply_stalled
from charlie_work.dead_worker_sweep.dead_sessions import classify_dead_sessions
from charlie_work.dead_worker_sweep.stalled_model import ProbeHealth
from charlie_work.devin_shell import SessionRecord
from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path
from charlie_work.devin_shell import _write_json

ISSUE = 3459
PID = 99999


def _write_launch_session(
    tmp_path: Path,
    *,
    minutes_old: int,
    issue: int = ISSUE,
) -> tuple[Path, Path, Path, datetime]:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    log_path = sessions_dir / f"issue-{issue}.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")
    mtime = now - timedelta(minutes=minutes_old)
    os.utime(log_path, (mtime.timestamp(), mtime.timestamp()))

    record = SessionRecord(
        issue_number=issue,
        branch=f"agent/issue-{issue}",
        worktree_path=str(tmp_path / "worktree"),
        prompt_path=str(tmp_path / "prompt.md"),
        command=("devin", "--prompt-file", str(tmp_path / "prompt.md")),
        pid=PID,
        started_at=(now - timedelta(minutes=minutes_old + 1)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
    )
    _write_json(devin_sidecar_path(sessions_dir, issue), record.to_dict())
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": [], "issues": {}}), encoding="utf-8")
    return sessions_dir, state_file, log_path, now


def _only_worker(sessions_dir: Path, issue: int = ISSUE):
    workers = [w for w in worker_module.iter_workers(sessions_dir) if w.issue_number == issue]
    assert len(workers) == 1
    return workers[0]


def _probe_health(
    tmp_path: Path,
    *,
    minutes_old: int,
    alive: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> bool:
    sessions_dir, state_file, _, now = _write_launch_session(tmp_path, minutes_old=minutes_old)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: alive)
    config = OrchestratorConfig()
    result = apply_stalled._serve(
        ProbeHealth(ISSUE),
        _only_worker(sessions_dir),
        sessions_dir=sessions_dir,
        state_file=state_file,
        config=config,
        now=now,
        write_gate=_wg(state_file),
    )
    return result.launch_stalled


def test_launch_stalled_is_true_inside_the_launch_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _probe_health(tmp_path, minutes_old=10, alive=True, monkeypatch=monkeypatch) is True


def test_launch_stalled_is_false_past_stall_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _probe_health(tmp_path, minutes_old=25, alive=True, monkeypatch=monkeypatch) is False


def test_launch_stalled_is_false_for_a_not_alive_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _probe_health(tmp_path, minutes_old=10, alive=False, monkeypatch=monkeypatch) is False


def test_launch_stalled_is_false_inside_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _probe_health(tmp_path, minutes_old=2, alive=True, monkeypatch=monkeypatch) is False


def _kill_spy(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    killed: list[int] = []

    def fake_kill(pid: int, expected_start_time: float | None = None) -> list[int]:
        killed.append(pid)
        return [pid]

    monkeypatch.setattr("charlie_work.write_gate.kill_process_tree", fake_kill)
    monkeypatch.setattr(
        "charlie_work.dead_worker_sweep.effects_sessions.sweep_orphan_processes",
        lambda worktree_path: [],
    )
    return killed


def test_dry_run_sweep_kills_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions_dir, state_file, _, now = _write_launch_session(tmp_path, minutes_old=10)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    killed = _kill_spy(monkeypatch)

    apply_stalled.run_stalled_sweep(
        sessions_dir,
        state_file,
        OrchestratorConfig(),
        write_gate=_wg(state_file, dry_run=True),
        now=now,
    )

    assert killed == []
    sidecar = json.loads(devin_sidecar_path(sessions_dir, ISSUE).read_text(encoding="utf-8"))
    assert sidecar.get("failure_kind") is None


def test_watchdog_disabled_does_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions_dir, state_file, _, now = _write_launch_session(tmp_path, minutes_old=10)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    killed = _kill_spy(monkeypatch)
    config = OrchestratorConfig(watchdog=WatchdogConfig(enabled=False))

    result = apply_stalled.run_stalled_sweep(
        sessions_dir,
        state_file,
        config,
        write_gate=_wg(state_file),
        now=now,
    )

    assert result == []
    assert killed == []


def test_dead_worker_sweep_later_returns_the_issue_to_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_dir, state_file, _, now = _write_launch_session(tmp_path, minutes_old=10)
    alive = {"value": True}
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: alive["value"])
    killed = _kill_spy(monkeypatch)
    config = OrchestratorConfig()

    entries = apply_stalled.run_stalled_sweep(
        sessions_dir,
        state_file,
        config,
        write_gate=_wg(state_file),
        now=now,
    )

    assert entries == [{"issue": ISSUE, "pid": PID}]
    assert killed == [PID]
    sidecar_path = devin_sidecar_path(sessions_dir, ISSUE)
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar["failure_kind"] == "launch_stalled"
    assert sidecar_path.exists()

    alive["value"] = False
    gh = FakeGitHub()
    gh.issues = [
        {
            "number": ISSUE,
            "title": "launch stall integration",
            "url": f"https://example.test/issues/{ISSUE}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = []

    classify_dead_sessions(
        sessions_dir,
        state_file,
        gh,
        config,
        write_gate=_wg(state_file),
        now=now + timedelta(minutes=1),
    )

    assert not sidecar_path.exists()
    assert (ISSUE, config.labels.in_progress) in gh.labels_removed
    assert (ISSUE, config.labels.ready) in gh.labels_added
    state = json.loads(state_file.read_text(encoding="utf-8"))
    relabeled = [e for e in state["events"] if e.get("kind") == "session_failed_relabeled"]
    assert len(relabeled) == 1
    assert relabeled[0]["payload"]["issue_number"] == ISSUE
    assert relabeled[0]["payload"]["failure_kind"] == "launch_stalled"
