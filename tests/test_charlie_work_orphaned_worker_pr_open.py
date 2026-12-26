from __future__ import annotations

import json
import sys
from pathlib import Path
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
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    load_state,
    save_state,
)
from charlie_work.workflow import OrchestratorApp


def test_orphaned_worker_approved_without_rework_status_still_drifts(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1109"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "approved",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)
    _write_flat_review_decision(paths, 100, "approved", "abc123")

    class FakeGitHubForOrphan(FakeGitHub):
        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-1109",
                }
            ]

    fake_gh = FakeGitHubForOrphan()
    fake_gh.issues.append(
        {
            "number": 1109,
            "title": "Test issue",
            "url": "https://example.test/issues/1109",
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
    entry = state["issues"]["1109"]

    assert entry.get("status") == "rework_requested"

    events = state.get("events", [])
    recovered = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert len(recovered) == 1
    assert recovered[0]["payload"]["reason"] == "dead_worker_with_approved_rework"
    assert [e for e in events if e.get("kind") == "orphaned_worker_drift"] == []


def test_orphaned_worker_drift_fingerprint_cleared_on_redispatch(
    tmp_path: Path, fake_host, monkeypatch
) -> None:
    from charlie_work.adapters import SessionDispatchResult

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self):
            super().__init__()
            self.issues = [
                *self.issues,
                {
                    "number": 457,
                    "title": "Orphan drift test",
                    "url": "https://example.test/issues/457",
                    "body": "",
                    "labels": [{"name": config.labels.needs_rework}],
                    "state": "OPEN",
                },
            ]

        def pr_list(self):
            return [
                {
                    "number": 100,
                    "headRefOid": "abc123",
                    "isCrossRepository": False,
                    "headRepository": {"owner": {"login": "test"}, "name": "repo"},
                    "headRefName": "agent/issue-457",
                }
            ]

        def issue_view(self, number: int):
            if number == 457:
                return {
                    "number": 457,
                    "title": "Orphan drift test",
                    "url": "https://example.test/issues/457",
                    "body": "",
                    "labels": [{"name": config.labels.needs_rework}],
                    "state": "OPEN",
                }
            return super().issue_view(number)

    fake_gh = FakeGitHubForOrphan()

    state = load_state(paths.state_file)
    state["issues"]["457"] = {
        "number": 457,
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["100"] = {
        "decision": "approved",
        "reviewed_head_sha": "abc123",
    }
    save_state(paths.state_file, state)

    pr_dir = paths.prs / "pr-100"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": None}),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    events = state.get("events", [])
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 1
    assert drift_events[0]["payload"]["reason"] == "dead_worker_unsafe_to_auto_reset"
    assert "orphan_drift_fingerprint" in state["issues"]["457"]

    state = load_state(paths.state_file)
    state["issues"]["457"]["status"] = "rework_requested"
    save_state(paths.state_file, state)

    rework_prompt = paths.prs / "pr-100" / "rework-prompt.md"
    rework_prompt.parent.mkdir(parents=True, exist_ok=True)
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
                pid=12345,
                process_start_time=0.0,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 1

    state = load_state(paths.state_file)
    assert state["issues"]["457"]["status"] == "dispatched"
    assert "orphan_drift_fingerprint" not in state["issues"]["457"]

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    events = state.get("events", [])
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 2, (
        f"Expected two orphaned_worker_drift events across dispatch generations, "
        f"got {len(drift_events)}"
    )


def test_orphaned_worker_unreviewed_open_pr_pending_file_advances_to_pr_open(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    in_progress = config.labels.in_progress
    pr_open = config.labels.pr_open

    state = load_state(paths.state_file)
    state["issues"]["1578"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["1585"] = {}
    save_state(paths.state_file, state)

    pr_dir = paths.prs / "pr-1585"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "pending"}), encoding="utf-8"
    )

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 1578,
                    "title": "Salvage wedge",
                    "url": "https://example.test/issues/1578",
                    "body": "Dead worker with open unreviewed PR",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = [
                {
                    "number": 1585,
                    "title": "Salvaged work for #1578",
                    "url": "https://example.test/pull/1585",
                    "headRefName": "agent/issue-1578-salvage-wedge",
                    "baseRefName": "main",
                    "headRefOid": "sha-deadbeef",
                    "mergeStateStatus": "CLEAN",
                    "body": "Closes #1578\n\nTests: regression coverage added.",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
            ]

    fake_gh = FakeGitHubForOrphan()

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1578"]
    assert entry["status"] == PASSIVE_OPEN_STATUS, (
        f"expected open_passive, got {entry['status']!r}"
    )
    assert entry.get("dispatched_at") is None

    events = state.get("events", [])
    advance_events = [e for e in events if e.get("kind") == "orphaned_worker_advanced_to_pr_open"]
    assert len(advance_events) == 1
    payload = advance_events[0]["payload"]
    assert payload["pr_number"] == 1585
    assert payload["reason"] == "dead_worker_unsafe_to_auto_reset_open_unreviewed_pr"

    assert (1578, in_progress) in fake_gh.labels_removed
    assert (1578, pr_open) in fake_gh.labels_added


def test_orphaned_worker_unreviewed_open_pr_advances_to_pr_open(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    in_progress = config.labels.in_progress
    pr_open = config.labels.pr_open

    state = load_state(paths.state_file)
    state["issues"]["1578"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["1585"] = {
        "reviewed_head_sha": None,
    }
    save_state(paths.state_file, state)

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 1578,
                    "title": "Salvage wedge",
                    "url": "https://example.test/issues/1578",
                    "body": "Dead worker with open unreviewed PR",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = [
                {
                    "number": 1585,
                    "title": "Salvaged work for #1578",
                    "url": "https://example.test/pull/1585",
                    "headRefName": "agent/issue-1578-salvage-wedge",
                    "baseRefName": "main",
                    "headRefOid": "sha-deadbeef",
                    "mergeStateStatus": "CLEAN",
                    "body": "Closes #1578\n\nTests: regression coverage added.",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
            ]

    fake_gh = FakeGitHubForOrphan()

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1578"]
    assert entry["status"] == PASSIVE_OPEN_STATUS, (
        f"expected open_passive, got {entry['status']!r}"
    )
    assert entry.get("dispatched_at") is None

    events = state.get("events", [])
    advance_events = [e for e in events if e.get("kind") == "orphaned_worker_advanced_to_pr_open"]
    assert len(advance_events) == 1
    payload = advance_events[0]["payload"]
    assert payload["pr_number"] == 1585
    assert payload["previous_status"] == "dispatched"
    assert payload["new_status"] == PASSIVE_OPEN_STATUS
    assert payload["reason"] == "dead_worker_unsafe_to_auto_reset_open_unreviewed_pr"
    assert payload["label_write_ok"] is True
    assert in_progress in payload["removed_labels"]

    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert drift_events == []

    assert (1578, in_progress) in fake_gh.labels_removed
    assert (1578, pr_open) in fake_gh.labels_added

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    events = state.get("events", [])
    advance_events = [e for e in events if e.get("kind") == "orphaned_worker_advanced_to_pr_open"]
    assert len(advance_events) == 1, "advance must not be re-emitted on the second pass"


def test_orphaned_worker_unreviewed_open_pr_credits_worker_death(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    in_progress = config.labels.in_progress
    pr_open = config.labels.pr_open

    state = load_state(paths.state_file)
    state["issues"]["1578"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
        "redispatch_at": ["2026-01-01T00:00:00Z"],
    }
    state["prs"]["1585"] = {
        "reviewed_head_sha": None,
    }
    save_state(paths.state_file, state)

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 1578,
                    "title": "Salvage wedge",
                    "url": "https://example.test/issues/1578",
                    "body": "Dead worker with open unreviewed PR",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = [
                {
                    "number": 1585,
                    "title": "Salvaged work for #1578",
                    "url": "https://example.test/pull/1585",
                    "headRefName": "agent/issue-1578-salvage-wedge",
                    "baseRefName": "main",
                    "headRefOid": "sha-deadbeef",
                    "mergeStateStatus": "CLEAN",
                    "body": "Closes #1578\n\nTests: regression coverage added.",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
            ]

    fake_gh = FakeGitHubForOrphan()

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1578"]
    assert entry["status"] == PASSIVE_OPEN_STATUS

    assert len(entry.get("worker_death_at", [])) == 1
    assert entry["redispatch_at"] == ["2026-01-01T00:00:00Z"]

    events = state.get("events", [])
    advance_events = [e for e in events if e.get("kind") == "orphaned_worker_advanced_to_pr_open"]
    assert len(advance_events) == 1
    payload = advance_events[0]["payload"]
    assert payload["reason"] == "dead_worker_unsafe_to_auto_reset_open_unreviewed_pr"
    assert "worker_death_at" in payload

    assert (1578, in_progress) in fake_gh.labels_removed
    assert (1578, pr_open) in fake_gh.labels_added


def test_orphaned_worker_unreviewed_open_pr_label_failure_falls_back_to_drift(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    in_progress = config.labels.in_progress

    state = load_state(paths.state_file)
    state["issues"]["1578"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["1585"] = {
        "reviewed_head_sha": None,
    }
    save_state(paths.state_file, state)

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 1578,
                    "title": "Salvage wedge",
                    "url": "https://example.test/issues/1578",
                    "body": "Dead worker with open unreviewed PR",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = [
                {
                    "number": 1585,
                    "title": "Salvaged work for #1578",
                    "url": "https://example.test/pull/1585",
                    "headRefName": "agent/issue-1578-salvage-wedge",
                    "baseRefName": "main",
                    "headRefOid": "sha-deadbeef",
                    "mergeStateStatus": "CLEAN",
                    "body": "Closes #1578\n\nTests: regression coverage added.",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
            ]

        def remove_issue_label(self, number: int, label: str) -> bool:
            return False

    fake_gh = FakeGitHubForOrphan()

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1578"]
    assert entry["status"] == "dispatched"

    events = state.get("events", [])
    advance_events = [e for e in events if e.get("kind") == "orphaned_worker_advanced_to_pr_open"]
    assert advance_events == [], "no advance event on label-write failure"
    drift_events = [
        e
        for e in events
        if e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_unsafe_to_auto_reset"
    ]
    assert len(drift_events) == 1, "conservative drift must be emitted on failure"


def test_orphaned_worker_unreviewed_pr_with_rework_status_advances_not_resets(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    in_progress = config.labels.in_progress
    pr_open = config.labels.pr_open

    state = load_state(paths.state_file)
    state["issues"]["1578"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    state["prs"]["1585"] = {
        "status": "rework_requested",
        "reviewed_head_sha": None,
    }
    save_state(paths.state_file, state)

    class FakeGitHubForOrphan(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 1578,
                    "title": "Both-lanes edge",
                    "url": "https://example.test/issues/1578",
                    "body": "Unreviewed PR with rework_requested status",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = [
                {
                    "number": 1585,
                    "title": "Salvaged work for #1578",
                    "url": "https://example.test/pull/1585",
                    "headRefName": "agent/issue-1578-both-lanes-edge",
                    "baseRefName": "main",
                    "headRefOid": "sha-deadbeef",
                    "mergeStateStatus": "CLEAN",
                    "body": "Closes #1578\n\nTests: regression coverage added.",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
            ]

    fake_gh = FakeGitHubForOrphan()

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1578"]

    assert entry["status"] == PASSIVE_OPEN_STATUS, (
        f"expected open_passive (#1128 lane), got {entry['status']!r}"
    )

    events = state.get("events", [])
    advance_events = [e for e in events if e.get("kind") == "orphaned_worker_advanced_to_pr_open"]
    assert len(advance_events) == 1, "#1128 advance must fire"
    assert (
        advance_events[0]["payload"]["reason"]
        == "dead_worker_unsafe_to_auto_reset_open_unreviewed_pr"
    )

    recovered_events = [e for e in events if e.get("kind") == "orphaned_worker_recovered"]
    assert recovered_events == [], "#1109 auto-reset must not misfire on a None-decision PR"

    clean_exit_drifts = [
        e
        for e in events
        if e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_clean_exit_no_op"
    ]
    assert clean_exit_drifts == [], "#1109 clean-exit-no-op drift must not misfire"

    assert (1578, in_progress) in fake_gh.labels_removed
    assert (1578, pr_open) in fake_gh.labels_added
