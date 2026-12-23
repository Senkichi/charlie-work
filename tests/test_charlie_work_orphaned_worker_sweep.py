from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
import pytest
from _dead_session_fixtures import _write_flat_review_decision
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from _host_fixtures import host_probe
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)


def test_orphaned_worker_sweep_records_worker_death_at_in_state(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 100, "request_changes", "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    terminal_path = sessions_dir / "issue-207.claude.terminal.json"
    terminal_path.write_text(
        json.dumps(
            {
                "pid": 99999,
                "exit_code": 1,
                "started_at": "2024-01-01T00:00:00Z",
                "ended_at": "2024-01-01T00:00:05Z",
                "duration_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"

    death_at = entry.get("worker_death_at")
    assert isinstance(death_at, list)
    assert len(death_at) == 1
    assert isinstance(death_at[0], str)

    datetime.fromisoformat(death_at[0].replace("Z", "+00:00"))

    events = state.get("events", [])
    recovered_events = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered_events) == 1
    payload = recovered_events[0]["payload"]
    assert payload["reason"] == "dead_worker_with_request_changes"
    assert payload.get("worker_death_at") == death_at[0]


def test_orphaned_worker_request_changes_recovered_with_watchdog_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=False, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1108"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 100, "request_changes", "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-1108",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 1108,
            "title": "Test issue",
            "url": "https://example.test/issues/1108",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1108"]

    assert entry.get("status") == "rework_requested"
    assert entry.get("dispatched_at") is None

    events = state.get("events", [])
    recovered_events = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered_events) == 1
    assert recovered_events[0]["payload"]["issue_number"] == 1108
    assert recovered_events[0]["payload"]["pr_number"] == 100
    assert recovered_events[0]["payload"]["reason"] == "dead_worker_with_request_changes"


def test_orphaned_worker_clean_exit_not_reset_to_rework(tmp_path: Path, monkeypatch) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 100, "request_changes", "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    terminal_path = sessions_dir / "issue-207.claude.terminal.json"
    terminal_path.write_text(
        json.dumps(
            {
                "pid": 99999,
                "exit_code": 0,
                "started_at": "2024-01-01T00:00:00Z",
                "ended_at": "2024-01-01T00:05:00Z",
                "duration_seconds": 300.0,
            }
        ),
        encoding="utf-8",
    )

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]

    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "rework_no_op"
    assert entry["worker_pid"] == 99999

    events = state.get("events", [])
    assert [e for e in events if e.get("kind") == "orphaned_worker_recovered"] == []
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 1
    payload = drift_events[0]["payload"]
    assert payload["reason"] == "dead_worker_clean_exit_no_op"
    assert payload["pid"] == 99999
    assert payload["exit_code"] == 0
    assert payload["duration_seconds"] == 300.0


def test_orphaned_worker_with_flag_and_open_pr_request_changes_recovered(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
        "orphan_flagged_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 100, "request_changes", "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]

    assert entry.get("status") == "rework_requested"
    assert entry.get("dispatched_at") is None
    assert entry["worker_pid"] == 99999
    assert entry["worker_process_start_time"] == 1234567890.0

    events = state.get("events", [])
    recovered_events = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered_events) == 1
    assert recovered_events[0]["payload"]["reason"] == "dead_worker_with_request_changes"


def test_orphaned_worker_crash_with_terminal_record_still_recovered(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 100, "request_changes", "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    terminal_path = sessions_dir / "issue-207.claude.terminal.json"
    terminal_path.write_text(
        json.dumps(
            {
                "pid": 99999,
                "exit_code": 1,
                "started_at": "2024-01-01T00:00:00Z",
                "ended_at": "2024-01-01T00:00:05Z",
                "duration_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"
    assert entry.get("dispatched_at") is None

    events = state.get("events", [])
    recovered_events = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered_events) == 1
    payload = recovered_events[0]["payload"]
    assert payload["reason"] == "dead_worker_with_request_changes"
    assert payload["pid"] == 99999
    assert payload["exit_code"] == 1
    assert payload["duration_seconds"] == 5.0


def test_orphaned_worker_no_pr_orphans_skips_bulk_issue_list(tmp_path: Path, monkeypatch) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)

    pr_decision_dir = paths.prs / "pr-100"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "abc123"}),
        encoding="utf-8",
    )

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.issue_list_calls = 0

        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

        def issue_list(self, labels=None, state=None):
            self.issue_list_calls += 1
            return super().issue_list(labels=labels, state=state)

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    assert fake_gh.issue_list_calls == 1


def _dead_worker_with_pr_sweep(
    tmp_path: Path,
    monkeypatch,
    *,
    decision: str | None,
    pr_state_status: str | None,
    issue_labels: list[dict[str, str]],
    failure_kind: str | None,
) -> tuple[dict[str, Any], FakeGitHub, OrchestratorConfig, Path]:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    entry: dict[str, Any] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    if failure_kind is not None:
        entry["dead_worker_failure_kind"] = failure_kind
    pr_state: dict[str, Any] = {"reviewed_head_sha": "abc123"}
    if decision is not None:
        pr_state["decision"] = decision
    if pr_state_status is not None:
        pr_state["status"] = pr_state_status

    state = load_state(paths.state_file)
    state["issues"]["207"] = entry
    state["prs"]["100"] = pr_state
    save_state(paths.state_file, state)
    if decision is not None:
        _write_flat_review_decision(paths, 100, decision, "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-207",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": issue_labels,
            "state": "OPEN",
        }
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "issue-207.claude.terminal.json").write_text(
        json.dumps(
            {
                "pid": 99999,
                "exit_code": 1,
                "started_at": "2024-01-01T00:00:00Z",
                "ended_at": "2024-01-01T00:00:05Z",
                "duration_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    return load_state(paths.state_file), fake_gh, config, paths


@pytest.mark.parametrize(
    ("failure_kind", "expect_credit"),
    [("rate_limited", False), ("stalled", True), (None, True)],
)
def test_dead_worker_request_changes_lane_death_credit_gated_by_failure_kind(
    tmp_path: Path, failure_kind: str | None, expect_credit: bool, monkeypatch
) -> None:
    state, _fake_gh, _config, _paths = _dead_worker_with_pr_sweep(
        tmp_path,
        decision="request_changes",
        pr_state_status=None,
        issue_labels=[],
        failure_kind=failure_kind,
        monkeypatch=monkeypatch,
    )

    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"
    if expect_credit:
        assert len(entry.get("worker_death_at") or []) == 1
    else:
        assert not entry.get("worker_death_at")
    recovered = [
        e
        for e in state.get("events", [])
        if e.get("kind") == "orphaned_worker_recovered"
        and e.get("payload", {}).get("issue_number") == 207
    ]
    assert len(recovered) == 1
    assert recovered[0]["payload"]["reason"] == "dead_worker_with_request_changes"


@pytest.mark.parametrize(
    ("failure_kind", "expect_credit"),
    [("rate_limited", False), ("stalled", True), (None, True)],
)
def test_dead_worker_approved_rework_lane_death_credit_gated_by_failure_kind(
    tmp_path: Path, failure_kind: str | None, expect_credit: bool, monkeypatch
) -> None:
    state, _fake_gh, _config, _paths = _dead_worker_with_pr_sweep(
        tmp_path,
        decision="approved",
        pr_state_status="rework_requested",
        issue_labels=[],
        failure_kind=failure_kind,
        monkeypatch=monkeypatch,
    )

    entry = state["issues"]["207"]
    assert entry.get("status") == "rework_requested"
    if expect_credit:
        assert len(entry.get("worker_death_at") or []) == 1
    else:
        assert not entry.get("worker_death_at")
    recovered = [
        e
        for e in state.get("events", [])
        if e.get("kind") == "orphaned_worker_recovered"
        and e.get("payload", {}).get("issue_number") == 207
    ]
    assert len(recovered) == 1
    assert recovered[0]["payload"]["reason"] == "dead_worker_with_approved_rework"


@pytest.mark.parametrize(
    ("failure_kind", "expect_credit"),
    [("rate_limited", False), ("stalled", True), (None, True)],
)
def test_dead_worker_unreviewed_pr_lane_death_credit_gated_by_failure_kind(
    tmp_path: Path, failure_kind: str | None, expect_credit: bool, monkeypatch
) -> None:
    from charlie_work.state import PASSIVE_OPEN_STATUS

    config = OrchestratorConfig()
    state, fake_gh, _config, _paths = _dead_worker_with_pr_sweep(
        tmp_path,
        decision=None,
        pr_state_status=None,
        issue_labels=[{"name": config.labels.in_progress}],
        failure_kind=failure_kind,
        monkeypatch=monkeypatch,
    )

    entry = state["issues"]["207"]
    assert entry.get("status") == PASSIVE_OPEN_STATUS
    if expect_credit:
        assert len(entry.get("worker_death_at") or []) == 1
    else:
        assert not entry.get("worker_death_at")
    assert (207, config.labels.pr_open) in fake_gh.labels_added
