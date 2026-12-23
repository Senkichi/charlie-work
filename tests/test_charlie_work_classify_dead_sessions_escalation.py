from __future__ import annotations

import json
import sys
from datetime import (
    UTC,
    datetime,
)
from pathlib import Path
from unittest.mock import patch
import pytest
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from _sessions_db_fixtures import make_sessions_db
from charlie_work.config import (
    AutoMergeConfig,
    DevinConfig,
    OrchestratorConfig,
    PostMortemConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.devin_shell import SessionRecord


def test_classify_dead_sessions_worker_blocked_escalates_and_suppresses_redispatch(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    worktree_path = str(tmp_path / "worktree")

    db_path = tmp_path / "sessions.db"
    make_sessions_db(
        db_path,
        session_id="sess-1",
        working_directory=worktree_path,
        created_at=now.isoformat(),
        rows=[
            {
                "role": "tool",
                "content": (
                    'Tool blocked: {"decision": "block", "reason": "push-gate hook rejected"}'
                ),
                "created_at": now.isoformat(),
            }
        ],
    )

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 42,
            "title": "Fix search",
            "url": "https://example.test/issues/42",
            "body": "Search is broken",
            "labels": [{"name": config.labels.in_progress}],
        }
    ]
    fake_gh.prs = []

    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("some work then silence\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path=worktree_path,
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=now.isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    assert (42, config.labels.ready) not in fake_gh.labels_added

    assert (42, config.labels.operator_queue) in fake_gh.labels_added
    assert (42, config.labels.in_progress) in fake_gh.labels_removed

    state = load_state(paths.state_file)
    issue_entry = state["issues"]["42"]
    assert issue_entry["status"] == "escalated"
    assert issue_entry["escalation_reason"] == "worker_blocked"

    event_kinds = [e["kind"] for e in state["events"] if e["payload"].get("issue_number") == 42]
    assert "session_failed_relabeled" not in event_kinds
    assert "session_failed_escalated" in event_kinds


def test_classify_dead_sessions_worker_blocked_log_tail_fallback_escalates_and_suppresses_redispatch(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import AutoMergeConfig, DevinConfig, PostMortemConfig
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.state import load_state

    now = datetime.now(UTC)
    worktree_path = str(tmp_path / "worktree")

    missing_db_path = tmp_path / "does-not-exist" / "sessions.db"

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        post_mortem=PostMortemConfig(db_path=str(missing_db_path)),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 42,
            "title": "Fix search",
            "url": "https://example.test/issues/42",
            "body": "Search is broken",
            "labels": [{"name": config.labels.in_progress}],
        }
    ]
    fake_gh.prs = []

    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-42.log"
    log_path.write_text("Error: A tool was rejected by the user.\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-42.json"
    record = SessionRecord(
        issue_number=42,
        branch="agent/issue-42-x",
        worktree_path=worktree_path,
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=now.isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    assert (42, config.labels.ready) not in fake_gh.labels_added

    assert (42, config.labels.operator_queue) in fake_gh.labels_added
    assert (42, config.labels.in_progress) in fake_gh.labels_removed

    state = load_state(paths.state_file)
    issue_entry = state["issues"]["42"]
    assert issue_entry["status"] == "escalated"
    assert issue_entry["escalation_reason"] == "worker_blocked"

    assert state.get("throttled_until") is None

    event_kinds = [e["kind"] for e in state["events"] if e["payload"].get("issue_number") == 42]
    assert "session_failed_relabeled" not in event_kinds
    assert "session_failed_escalated" in event_kinds


@pytest.mark.real_activity_probe_live
def test_classify_dead_sessions_retains_sidecar_on_inconclusive_probe(
    tmp_path: Path,
) -> None:
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "no-such-sessions.db")),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 343,
            "title": "Ghost sidecar issue",
            "url": "https://example.test/issues/343",
            "body": "x",
            "labels": [{"name": config.labels.in_progress}],
        }
    ]
    fake_gh.prs = []

    sessions_dir = paths.root / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-343.log"
    log_path.write_text("Working...\n", encoding="utf-8")

    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sidecar_path = devin_sidecar_path(sessions_dir, 343)
    record = SessionRecord(
        issue_number=343,
        branch="agent/issue-343-x",
        worktree_path=str(tmp_path / "worktree-343"),
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=54321,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        process_start_time=1_700_000_000.0,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    with patch("charlie_work.worker_fate.is_alive", return_value=False):
        _classify_dead_sessions_and_update_throttle_state(
            sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
        )

    assert sidecar_path.exists(), "sidecar must be RETAINED when the probe is inconclusive"
    assert (343, config.labels.in_progress) not in fake_gh.labels_removed
    assert (343, config.labels.ready) not in fake_gh.labels_added

    persisted = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert persisted.get("inconclusive_probe_deferred_count") == 1


def test_classify_dead_sessions_reaps_sidecar_when_probe_conclusively_stale(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    from charlie_work.devin_shell import SessionRecord
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 344,
            "title": "Genuinely dead worker",
            "url": "https://example.test/issues/344",
            "body": "x",
            "labels": [{"name": config.labels.in_progress}],
        }
    ]
    fake_gh.prs = []

    sessions_dir = paths.root / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-344.log"
    log_path.write_text("Working...\n", encoding="utf-8")

    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sidecar_path = devin_sidecar_path(sessions_dir, 344)
    record = SessionRecord(
        issue_number=344,
        branch="agent/issue-344-x",
        worktree_path=str(tmp_path / "worktree-344"),
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=54322,
        started_at=(datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        process_start_time=1_700_000_000.0,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    from charlie_work.post_mortem import ActivitySource, RealActivityProbe

    stale_probe = RealActivityProbe(
        sources=(
            ActivitySource(
                name="devin_per_pid_log",
                timestamp=datetime.now(UTC) - timedelta(hours=2),
                staleness_seconds=7200.0,
                error=None,
            ),
        )
    )

    with (
        patch("charlie_work.worker_fate.is_alive", return_value=False),
        patch("charlie_work.worker.real_activity_probe_for", return_value=stale_probe),
    ):
        _classify_dead_sessions_and_update_throttle_state(
            sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
        )

    assert not sidecar_path.exists(), "a conclusively-stale probe must still allow reaping"
    assert (344, config.labels.in_progress) in fake_gh.labels_removed
    assert (344, config.labels.ready) in fake_gh.labels_added


def test_classify_dead_sessions_no_open_pr_happy_path_reclaims_in_one_pass(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig, DevinConfig as DevinCfg
    from charlie_work.devin_shell import SessionRecord
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinCfg(
            dispatch_command=(sys.executable, "-c", "import sys; print('ok')"),
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 99,
            "title": "Fix thing",
            "url": "https://example.test/issues/99",
            "body": "Broken",
            "labels": [{"name": config.labels.in_progress}],
        }
    ]

    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-99.log"
    log_path.write_text("Some work done, then the process died.\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-99.json"
    record = SessionRecord(
        issue_number=99,
        branch="agent/issue-99-x",
        worktree_path="/tmp/worktree-99",
        prompt_path="/tmp/prompt-99.md",
        command=("devin", "--prompt-file", "/tmp/prompt-99.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    import json

    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    assert (99, config.labels.in_progress) in fake_gh.labels_removed
    assert (99, config.labels.ready) in fake_gh.labels_added

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "session_failed_relabeled"]
    assert len(events) == 1
    assert events[0]["payload"]["label_write_ok"] is True
    assert events[0]["payload"]["added_ready"] is True
    assert (
        state["issues"]["99"]["redispatch_at"] and len(state["issues"]["99"]["redispatch_at"]) == 1
    )

    assert not sidecar_path.exists()
