from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.worktree import worktree_path_for_branch
from charlie_work.write_gate import WriteGate

from _fakes_github import FakeGitHub
from _host_fixtures import host_probe


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _write_blocked_outcome(worktree_path: Path, reason_kind: str, detail: str) -> None:
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome = {"outcome": "blocked", "reason_kind": reason_kind, "detail": detail}
    (worktree_path / ".worker-outcome.json").write_text(json.dumps(outcome), encoding="utf-8")


def test_blocked_outcome_routes_to_operator_queue_on_first_pass(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    issue_number = 1453
    branch = "agent/issue-1453-test"
    state = load_state(paths.state_file)
    state["issues"][str(issue_number)] = {
        "status": "dispatched",
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    _write_blocked_outcome(
        worktree_path,
        reason_kind="cross_repo_scope",
        detail="The fix targets job-cannon, not this repo.",
    )

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "test issue",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    st = load_state(paths.state_file)
    entry = st["issues"][str(issue_number)]

    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_declared_blocked"

    assert (issue_number, config.labels.in_progress) in fake_gh.labels_removed
    assert (issue_number, config.labels.human_needed) in fake_gh.labels_added
    assert (issue_number, config.labels.ready) not in fake_gh.labels_added

    assert (issue_number, config.labels.operator_queue) in fake_gh.labels_added
    assert (issue_number, config.labels.human_needed) in fake_gh.labels_removed

    blocked_events = [
        e for e in st.get("events", []) if e.get("kind") == "worker_declared_blocked"
    ]
    assert len(blocked_events) == 1
    payload = blocked_events[0]["payload"]
    assert payload["reason_kind"] == "cross_repo_scope"
    assert payload["detail"] == "The fix targets job-cannon, not this repo."
    assert payload["reason"] == "worker_declared_blocked"

    redispatch_at = entry.get("orphan_redispatch_at", [])
    assert len(redispatch_at) <= 1

    cap_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(cap_events) == 0

    drift_events = [
        e
        for e in st.get("events", [])
        if e.get("kind") == "orphaned_worker_drift"
        and e.get("payload", {}).get("reason") == "dead_worker_no_open_pr"
    ]
    assert len(drift_events) == 0


def test_no_outcome_file_keeps_redispatch_behavior(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    issue_number = 1454
    branch = "agent/issue-1454-test"
    state = load_state(paths.state_file)
    state["issues"][str(issue_number)] = {
        "status": "dispatched",
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "test issue",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    st = load_state(paths.state_file)
    entry = st["issues"][str(issue_number)]

    assert entry["status"] == "dispatched"
    assert entry.get("escalation_reason") is None

    blocked_events = [
        e for e in st.get("events", []) if e.get("kind") == "worker_declared_blocked"
    ]
    assert len(blocked_events) == 0

    redispatch_at = entry.get("orphan_redispatch_at", [])
    assert len(redispatch_at) == 1


def test_leftover_terminal_outcome_older_than_dispatch_is_not_laundered_as_fresh(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.process_utils import write_worker_terminal_status
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    issue_number = 1455
    branch = "agent/issue-1455-test"

    leftover_written_at = "2026-09-29T00:00:00Z"
    leftover_mtime_epoch = datetime(2026, 9, 29, 0, 0, 0, tzinfo=UTC).timestamp()
    dispatch_2_started_at = "2026-09-29T00:10:00Z"
    watcher_ended_at = "2026-09-29T00:20:00Z"

    state = load_state(paths.state_file)
    state["issues"][str(issue_number)] = {
        "status": "dispatched",
        "dispatched_at": dispatch_2_started_at,
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    _write_blocked_outcome(
        worktree_path,
        reason_kind="cross_repo_scope",
        detail="dispatch #1's stale declaration",
    )
    outcome_path = worktree_path / ".worker-outcome.json"
    os.utime(outcome_path, (leftover_mtime_epoch, leftover_mtime_epoch))

    terminal_path = sessions_dir / f"issue-{issue_number}.devin.terminal.json"
    write_worker_terminal_status(
        terminal_path,
        pid=99999,
        exit_code=1,
        started_at=dispatch_2_started_at,
        ended_at=watcher_ended_at,
        duration_seconds=600.0,
        worker_outcome={
            "outcome": "blocked",
            "reason_kind": "cross_repo_scope",
            "detail": "dispatch #1's stale declaration",
        },
        worker_outcome_written_at=leftover_written_at,
    )

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "test issue",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    st = load_state(paths.state_file)
    entry = st["issues"][str(issue_number)]

    assert entry["status"] == "dispatched", (
        f"leftover outcome laundered as fresh: status={entry['status']!r}"
    )
    assert entry.get("escalation_reason") is None

    blocked_events = [
        e for e in st.get("events", []) if e.get("kind") == "worker_declared_blocked"
    ]
    assert len(blocked_events) == 0


_STALE_ISSUE = 1456
_STALE_DISPATCH_2_STARTED_AT = "2026-09-29T00:10:00Z"


def _stale_leftover_bed(tmp_path: Path) -> tuple[Any, Any, Path, Any]:
    from charlie_work.process_utils import write_worker_terminal_status

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    issue_number = _STALE_ISSUE
    branch = "agent/issue-1456-test"

    leftover_written_at = "2026-09-29T00:00:00Z"
    leftover_mtime_epoch = datetime(2026, 9, 29, 0, 0, 0, tzinfo=UTC).timestamp()
    dispatch_2_started_at = _STALE_DISPATCH_2_STARTED_AT
    watcher_ended_at = "2026-09-29T00:20:00Z"

    state = load_state(paths.state_file)
    state["issues"][str(issue_number)] = {
        "status": "dispatched",
        "dispatched_at": dispatch_2_started_at,
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "branch_name": branch,
        "adapter": "devin",
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    _write_blocked_outcome(
        worktree_path,
        reason_kind="cross_repo_scope",
        detail="dispatch #1's stale declaration",
    )
    outcome_path = worktree_path / ".worker-outcome.json"
    os.utime(outcome_path, (leftover_mtime_epoch, leftover_mtime_epoch))

    terminal_path = sessions_dir / f"issue-{issue_number}.devin.terminal.json"
    write_worker_terminal_status(
        terminal_path,
        pid=99999,
        exit_code=1,
        started_at=dispatch_2_started_at,
        ended_at=watcher_ended_at,
        duration_seconds=600.0,
        worker_outcome={
            "outcome": "blocked",
            "reason_kind": "cross_repo_scope",
            "detail": "dispatch #1's stale declaration",
        },
        worker_outcome_written_at=leftover_written_at,
    )

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "test issue",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    return config, paths, sessions_dir, fake_gh


def test_stale_leftover_outcome_emits_worker_evidence_stale_event(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.instrumentation import query_events
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config, paths, sessions_dir, fake_gh = _stale_leftover_bed(tmp_path)
    issue_number = _STALE_ISSUE
    dispatch_2_started_at = _STALE_DISPATCH_2_STARTED_AT

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    stale_events = query_events(paths.state_file, kind="worker_evidence_stale")
    assert len(stale_events) >= 1, "no worker_evidence_stale signal reached events.db"
    for event in stale_events:
        assert event["level"] == "warning"
        raw_payload = event["payload"]
        payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        assert payload["issue_number"] == issue_number
        assert payload["reason"] == "older_than_dispatch"
        assert payload["adapter"] == "devin"
        assert payload["dispatched_at"] == dispatch_2_started_at

    st = load_state(paths.state_file)
    entry = st["issues"][str(issue_number)]
    assert entry.get("stale_evidence_reported"), "dedup marker was never persisted"
    reported_before = list(entry["stale_evidence_reported"])
    count_before = len(query_events(paths.state_file, kind="worker_evidence_stale"))

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    st_after = load_state(paths.state_file)
    assert st_after["issues"][str(issue_number)]["stale_evidence_reported"] == reported_before
    count_after = len(query_events(paths.state_file, kind="worker_evidence_stale"))
    assert count_after == count_before, "same stale candidate re-emitted on the next pass"


def test_permission_denial_blocked_outcome_is_not_operator_escalated(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    issue_number = 2010
    branch = "agent/issue-2010-test"
    state = load_state(paths.state_file)
    state["issues"][str(issue_number)] = {
        "status": "dispatched",
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    _write_blocked_outcome(
        worktree_path,
        reason_kind="other",
        detail="Bash was denied. If you approve command execution, I can finish these steps.",
    )

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "test issue",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    st = load_state(paths.state_file)
    entry = st["issues"][str(issue_number)]

    st = load_state(paths.state_file)
    entry = st["issues"][str(issue_number)]
    assert entry.get("escalation_reason") != "worker_declared_blocked"
    assert entry["status"] != "escalated"
    assert not [e for e in st.get("events", []) if e.get("kind") == "worker_declared_blocked"]


def test_dry_run_no_pr_precompute_writes_no_stale_event_or_marker(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.instrumentation import query_events
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config, paths, sessions_dir, fake_gh = _stale_leftover_bed(tmp_path)

    def sweep(monkeypatch, *, dry_run: bool) -> None:
        with (
            host_probe(monkeypatch, alive=False),
            patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
            patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
        ):
            _detect_and_handle_orphaned_workers(
                sessions_dir,
                paths.state_file,
                config,
                fake_gh,
                write_gate=_wg(paths.state_file, dry_run=dry_run),
            )

    sweep(dry_run=True, monkeypatch=monkeypatch)
    assert query_events(paths.state_file, kind="worker_evidence_stale") == []
    entry = load_state(paths.state_file)["issues"][str(_STALE_ISSUE)]
    assert not entry.get("stale_evidence_reported")

    sweep(dry_run=False, monkeypatch=monkeypatch)
    assert len(query_events(paths.state_file, kind="worker_evidence_stale")) >= 1
