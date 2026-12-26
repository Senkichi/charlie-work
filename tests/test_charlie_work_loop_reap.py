from __future__ import annotations

import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from _fakes_github import FakeGitHub
from charlie_work.config import (
    DevinConfig,
    NotifyConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_loop_dead_session_notifies_when_watchdog_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.devin_shell import SessionRecord, _sidecar_path as devin_sidecar_path

    issue_number = 706
    config = OrchestratorConfig(
        watchdog=WatchdogConfig(
            enabled=False,
            stall_minutes=20,
            max_inconclusive_probe_deferrals=0,
        ),
        notify=NotifyConfig(enabled=True, sink="file", file_path=""),
        review_dispatch=ReviewDispatchConfig(enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)

    with state_lock(paths.state_file):
        save_state(
            paths.state_file,
            {
                "version": 1,
                "issues": {
                    str(issue_number): {
                        "status": "dispatched",
                        "branch_name": f"agent/issue-{issue_number}-test",
                        "worker_pid": 99999,
                        "worker_process_start_time": 1234567890.0,
                    }
                },
                "prs": {},
                "events": [],
            },
        )

    sessions_dir = paths.root / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / f"issue-{issue_number}.log"
    log_path.write_text("Session log\n", encoding="utf-8")
    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    record = SessionRecord(
        issue_number=issue_number,
        branch=f"agent/issue-{issue_number}-test",
        worktree_path="/tmp/worktree-706",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "Test issue 706",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "Test",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    captured: list[Any] = []
    monkeypatch.setattr(
        "charlie_work.workflow.emit_digest",
        lambda notify_config, digest: captured.append(digest),
    )

    result = app.loop(limit=0)

    assert result.ok is True
    dead_digests = [d for d in captured if any(t.health == "DEAD" for t in d.transitions)]
    assert len(dead_digests) == 1, (
        f"Expected exactly one DEAD notify digest, got {len(dead_digests)} (captured: {captured})"
    )
    transition = dead_digests[0].transitions[0]
    assert transition.issue_number == issue_number
    assert transition.health == "DEAD"
    assert not sidecar_path.exists()


def test_loop_classifies_dead_sessions_and_sets_throttle_state(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    frozen_now = datetime.now(UTC) + timedelta(hours=1)
    os.utime(log_path, (frozen_now.timestamp(), frozen_now.timestamp()))
    app.loop(limit=0, now=frozen_now)

    state = load_state(paths.state_file)
    assert state.get("throttled_until") is not None

    throttle_time = datetime.fromisoformat(state["throttled_until"].replace("Z", "+00:00"))
    expected_time = (
        frozen_now + timedelta(minutes=10, seconds=config.runtime.throttle_resume_margin_s)
    ).replace(microsecond=0)
    assert throttle_time == expected_time

    fake_gh.issues = [
        {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "body": "Search is broken",
            "labels": [{"name": "automated-ready"}],
        }
    ]

    app.gh.prs[0]["state"] = "CLOSED"
    dispatch_result = app.dispatch(limit=1)
    assert dispatch_result.ok is False
    assert "deferred" in dispatch_result.message.lower()
    assert dispatch_result.data["selected_count"] == 0


def test_loop_wires_persist_inconclusive_probe_counter_false_to_dead_lane(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import (
        _classify_dead_sessions_and_update_throttle_state as real_classify_dead_sessions,
    )

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    with patch(
        "charlie_work.workflow._classify_dead_sessions_and_update_throttle_state",
        wraps=real_classify_dead_sessions,
    ) as mock_classify:
        app.loop(limit=0)

    mock_classify.assert_called_once()
    assert mock_classify.call_args.kwargs["persist_inconclusive_probe_counter"] is False


def test_loop_reaps_launch_failure_sidecar_and_reports_reaped(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(sessions_dir / "issue-42.log"),
        error="devin binary not found",
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    result = app.loop(limit=0)

    assert not sidecar_path.exists()
    reaped = result.data.get("reaped", [])
    assert len(reaped) == 1
    assert reaped[0]["issue_number"] == 42
    assert reaped[0]["failure_kind"] == "launch_failed"
    assert reaped[0]["error"] == "devin binary not found"


def test_loop_launch_failure_with_throttle_signature_persists_throttled_until(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime, timedelta

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="Reached overall message rate limit. Your limit will reset in 10 minutes.",
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    frozen_now = datetime.now(UTC)
    os.utime(log_path, (frozen_now.timestamp(), frozen_now.timestamp()))
    result = app.loop(limit=0, now=frozen_now)

    reaped = result.data.get("reaped", [])
    matching = [entry for entry in reaped if entry["issue_number"] == 42]
    assert len(matching) == 1
    assert not sidecar_path.exists()

    state = load_state(paths.state_file)
    assert state.get("throttled_until") is not None
    throttle_time = datetime.fromisoformat(state["throttled_until"].replace("Z", "+00:00"))
    expected_time = (
        frozen_now + timedelta(minutes=10, seconds=config.runtime.throttle_resume_margin_s)
    ).replace(microsecond=0)
    assert throttle_time == expected_time


def test_loop_pid_none_no_error_not_classified_as_launch_failed(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(sessions_dir / "issue-42.log"),
        error=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    result = app.loop(limit=0)

    reaped = result.data.get("reaped", [])
    matching = [entry for entry in reaped if entry["issue_number"] == 42]
    assert len(matching) == 1
    assert matching[0]["failure_kind"] != "launch_failed"


def test_loop_reaps_stalled_session_with_no_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from charlie_work.devin_shell import SessionRecord

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=False)

    sessions_dir = app._layout.sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_file = sessions_dir / "issue-123.json"
    log_file = sessions_dir / "issue-123.log"

    log_file.write_text("working on issue\nmaking progress\n", encoding="utf-8")
    old_time = datetime.now(UTC) - timedelta(minutes=25)
    timestamp = old_time.timestamp()
    os.utime(log_file, (timestamp, timestamp))

    session_record = SessionRecord(
        issue_number=123,
        branch="agent/issue-123-fix-search",
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        prompt_path=str(
            tmp_path / ".var" / "charlie-work" / "issues" / "issue-123" / "worker-prompt.md"
        ),
        command=("devin", "--prompt-file", "{prompt_path}"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat(),
        log_path=str(log_file),
        process_start_time=time.time(),
    )
    session_file.write_text(json.dumps(session_record.to_dict()), encoding="utf-8")

    from charlie_work.dead_worker_sweep import effects_sessions

    orphan_sweep_calls: list[str] = []

    def _record_orphan_sweep(worktree_path: str) -> list:
        orphan_sweep_calls.append(worktree_path)
        return []

    monkeypatch.setattr(effects_sessions, "sweep_orphan_processes", _record_orphan_sweep)

    fake_gh.issues = []
    fake_gh.prs = []

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.loop()

    assert result.ok is True
    updated_session = json.loads(session_file.read_text(encoding="utf-8"))
    assert updated_session.get("failure_kind") == "stalled"
    assert orphan_sweep_calls == [session_record.worktree_path]


def test_loop_advances_inconclusive_probe_deferral_counter_once_per_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime
    from charlie_work import workflow as workflow_module
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.post_mortem import ActivitySource, RealActivityProbe

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(
            enabled=True, stall_minutes=20, max_inconclusive_probe_deferrals=10
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = []
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=False)

    sessions_dir = app._layout.sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_file = sessions_dir / "issue-343.json"
    log_file = sessions_dir / "issue-343.log"
    log_file.write_text("working on issue\n", encoding="utf-8")

    session_record = SessionRecord(
        issue_number=343,
        branch="agent/issue-343-fix",
        worktree_path=str(tmp_path / "worktrees" / "agent-343"),
        prompt_path=str(
            tmp_path / ".var" / "charlie-work" / "issues" / "issue-343" / "worker-prompt.md"
        ),
        command=("devin", "--prompt-file", "{prompt_path}"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat(),
        log_path=str(log_file),
        process_start_time=time.time(),
    )
    session_file.write_text(json.dumps(session_record.to_dict()), encoding="utf-8")

    def _inconclusive_probe(view: Any, cfg: Any, now: Any) -> RealActivityProbe:
        return RealActivityProbe(
            sources=(
                ActivitySource(
                    name="sessions.db",
                    timestamp=None,
                    staleness_seconds=None,
                    error="message_nodes query failed",
                ),
            )
        )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _inconclusive_probe)
    monkeypatch.setattr(
        workflow_module,
        "_classify_dead_sessions_and_update_throttle_state",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        workflow_module,
        "_sweep_orphan_processes_for_dead_sessions",
        lambda *args, **kwargs: None,
    )

    result = app.loop(limit=0)
    assert result.ok is True

    sidecar = json.loads(session_file.read_text(encoding="utf-8"))
    assert sidecar.get("inconclusive_probe_deferred_count") == 1
    assert sidecar.get("failure_kind") is None

    result = app.loop(limit=0)
    assert result.ok is True
    sidecar = json.loads(session_file.read_text(encoding="utf-8"))
    assert sidecar.get("inconclusive_probe_deferred_count") == 2
    assert sidecar.get("failure_kind") is None
