from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from _fakes_github import FakeGitHub
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import DevinConfig, OrchestratorConfig, PostMortemConfig, WatchdogConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_status_includes_workers_section(tmp_path: Path) -> None:
    from datetime import UTC, datetime
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithWorkers(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = []

        def issue_list(self, labels=None, state=None):
            return self.issues

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return set()

    fake_gh = FakeGitHubWithWorkers()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_file = sessions_dir / "issue-167.log"
    log_file.write_text("working on issue\n", encoding="utf-8")

    sidecar = sessions_dir / "issue-167.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": 167,
                "branch": "agent/issue-167",
                "worktree_path": "/fake/path",
                "prompt_path": "/fake/prompt",
                "command": ["devin", "--print"],
                "pid": 12345,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_file),
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.status()

    assert "workers" in result.data
    assert isinstance(result.data["workers"], list)
    assert len(result.data["workers"]) == 1

    worker = result.data["workers"][0]
    assert worker["issue"] == 167
    assert worker["adapter"] == "devin"
    assert worker["repo"] == "test-owner/test-repo"
    assert "health" in worker
    assert "runtime_seconds" in worker
    assert "last_activity_at" in worker
    assert worker["tool_calls"] is None
    assert worker["tokens"] is None
    assert worker["cost_usd"] is None


def test_status_workers_section_claude_code_rework_layout(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(devin=DevinConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithWorkers(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = []

        def issue_list(self, labels=None, state=None):
            return self.issues

        def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
            return set()

    fake_gh = FakeGitHubWithWorkers()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    issue_number = 329
    log_file = sessions_dir / f"issue-{issue_number}-rework.claude.log"
    log_file.write_text("reworking issue\n", encoding="utf-8")

    stale_events_file = sessions_dir / f"issue-{issue_number}.events.jsonl"
    stale_events_file.write_text(
        '{"type": "tool_call", "tokens": 111, "cost_usd": 0.11}\n',
        encoding="utf-8",
    )

    events_file = sessions_dir / f"issue-{issue_number}-rework.events.jsonl"
    events_file.write_text(
        '{"type": "tool_call", "tokens": 987654, "cost_usd": 12.34}\n{"type": "tool_call"}\n',
        encoding="utf-8",
    )

    record = ClaudeWorkerRecord(
        issue_number=issue_number,
        branch=f"agent/issue-{issue_number}",
        worktree_path="/fake/path",
        prompt_path="/fake/prompt",
        command=("claude", "-p"),
        pid=54321,
        started_at=datetime.now(UTC).isoformat(),
        log_path=str(log_file),
    )
    sidecar = sessions_dir / f"issue-{issue_number}-rework.claude.json"
    sidecar.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.status()

    assert len(result.data["workers"]) == 1
    worker = result.data["workers"][0]
    assert worker["issue"] == issue_number
    assert worker["adapter"] == "claude-code"
    assert worker["tool_calls"] == 2
    assert worker["tokens"] == 987654
    assert worker["cost_usd"] == 12.34


@pytest.mark.real_activity_probe_live
def test_status_workers_not_killed_when_real_activity_probe_fresh(tmp_path: Path) -> None:
    from datetime import timedelta

    config = OrchestratorConfig(
        devin=DevinConfig(),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    issue_number = 303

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

    sidecar_path = sessions_dir / f"issue-{issue_number}.claude.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": issue_number,
                "branch": f"agent/issue-{issue_number}",
                "worktree_path": str(tmp_path / "worktree"),
                "prompt_path": str(tmp_path / "prompt.md"),
                "command": ["claude", "prompt.md"],
                "pid": 77777,
                "started_at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
                "log_path": str(log_path),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.status()

    workers = [w for w in result.data["workers"] if w["issue"] == issue_number]
    assert len(workers) == 1
    assert workers[0]["health"] == "healthy"


@pytest.mark.real_activity_probe_live
def test_status_workers_surfaces_corroboration_alive_but_polling(tmp_path: Path) -> None:
    from datetime import timedelta

    config = OrchestratorConfig(
        devin=DevinConfig(),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    old_time = datetime.now(UTC) - timedelta(minutes=30)
    fresh_time = datetime.now(UTC) - timedelta(minutes=1)

    def _plant_claude_worker(issue_number: int, *, fresh_corroboration: bool) -> None:
        log_path = sessions_dir / f"issue-{issue_number}.claude.log"
        log_path.write_text("Working on task...\nLast line", encoding="utf-8")
        os.utime(log_path, (time.time(), old_time.timestamp()))

        events_path = sessions_dir / f"issue-{issue_number}.events.jsonl"
        ts = fresh_time if fresh_corroboration else old_time
        events_path.write_text(
            f'{{"type": "tool_call", "timestamp": "{ts.isoformat()}"}}\n',
            encoding="utf-8",
        )
        os.utime(events_path, (time.time(), ts.timestamp()))

        sidecar_path = sessions_dir / f"issue-{issue_number}.claude.json"
        sidecar_path.write_text(
            json.dumps(
                {
                    "issue_number": issue_number,
                    "branch": f"agent/issue-{issue_number}",
                    "worktree_path": str(tmp_path / f"worktree-{issue_number}"),
                    "prompt_path": str(tmp_path / "prompt.md"),
                    "command": ["claude", "prompt.md"],
                    "pid": 70000 + issue_number,
                    "started_at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
                    "log_path": str(log_path),
                    "error": None,
                    "failure_kind": None,
                    "process_start_time": 1710000000.0,
                    "reclaimed": None,
                    "last_activity_at": old_time.isoformat(),
                    "log_bytes": len("Working on task...\nLast line"),
                }
            ),
            encoding="utf-8",
        )

    _plant_claude_worker(1346, fresh_corroboration=True)
    _plant_claude_worker(1347, fresh_corroboration=False)

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        result = app.status()

    by_issue = {w["issue"]: w for w in result.data["workers"]}
    assert set(by_issue) == {1346, 1347}

    alive_polling = by_issue[1346]
    assert alive_polling["health"] == "healthy"
    assert alive_polling["corroboration_fresh"] is True
    assert alive_polling["last_corroborated_activity_at"] is not None
    assert alive_polling["last_corroborated_activity_source"] is not None

    stalled = by_issue[1347]
    assert stalled["health"] == "stalled"
    assert stalled["corroboration_fresh"] is False

    assert alive_polling["last_activity_at"] is not None
    assert stalled["last_activity_at"] is not None
    assert alive_polling["corroboration_fresh"] is not stalled["corroboration_fresh"]


def test_status_workers_empty_when_no_live_sessions(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.status()

    assert "workers" in result.data
    assert isinstance(result.data["workers"], list)
    assert len(result.data["workers"]) == 0
