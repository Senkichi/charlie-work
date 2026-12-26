from __future__ import annotations

import subprocess
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _wg,
)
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


def test_orphan_sweep_redispatch_cap_escalates_after_no_progress_loop(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2026-08-14T00:00:00Z",
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR()
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    def _run_sweep(monkeypatch) -> None:
        with host_probe(monkeypatch, alive=False):
            _detect_and_handle_orphaned_workers(
                sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
            )

    def _simulate_redispatch(dispatch_index: int) -> None:
        st = load_state(paths.state_file)
        entry = st["issues"]["1243"]
        entry.pop("orphan_flagged_at", None)
        entry.pop("orphan_drift_fingerprint", None)
        entry.pop("orphan_drift_at", None)
        entry["dispatched_at"] = f"2026-08-14T00:0{dispatch_index}:00Z"
        fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]
        fake_gh.labels_added = []
        fake_gh.labels_removed = []
        save_state(paths.state_file, st)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    assert st["issues"]["1243"].get("status") == "dispatched"
    assert st["issues"]["1243"].get("orphan_redispatch_head_sha") == "none:none"
    assert len(st["issues"]["1243"].get("orphan_redispatch_at", [])) == 1
    fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]

    _simulate_redispatch(2)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    assert st["issues"]["1243"].get("status") == "dispatched"
    assert len(st["issues"]["1243"].get("orphan_redispatch_at", [])) == 2
    fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]

    _simulate_redispatch(3)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    assert st["issues"]["1243"].get("status") == "dispatched"
    assert len(st["issues"]["1243"].get("orphan_redispatch_at", [])) == 3
    fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]

    _simulate_redispatch(4)

    _run_sweep(monkeypatch=monkeypatch)
    st = load_state(paths.state_file)
    entry = st["issues"]["1243"]
    assert entry.get("status") == "escalated"
    assert entry.get("escalation_reason") == "orphan_sweep_redispatch_cap_exceeded"
    assert entry.get("reason_class") == "mechanical"

    escalated_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["issue_number"] == 1243
    assert escalated_events[0]["payload"]["redispatch_count"] == 4
    assert escalated_events[0]["payload"]["reason"] == "orphan_sweep_redispatch_cap_exceeded"

    relabel_events = [
        e
        for e in st.get("events", [])
        if e.get("kind") == "session_failed_relabeled"
        and e["payload"].get("reason") == "dead_worker_no_open_pr_orphan_sweep"
    ]
    assert len(relabel_events) == 3


def test_orphan_sweep_redispatch_cap_resets_on_moving_head(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import patch

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    base_time = datetime.now(UTC)
    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": base_time.isoformat().replace("+00:00", "Z"),
        "branch_name": "agent/issue-1243-test",
        "orphan_redispatch_head_sha": "none:none",
        "orphan_redispatch_at": [
            (base_time - timedelta(minutes=i * 10)).isoformat().replace("+00:00", "Z")
            for i in range(4)
        ],
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    new_sha = "abc123def456"
    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=new_sha),
        patch("charlie_work.workflow.worktree_head_sha", return_value=None),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    st = load_state(paths.state_file)
    entry = st["issues"]["1243"]

    assert entry.get("status") == "dispatched"
    assert entry.get("escalation_reason") is None

    assert entry.get("orphan_redispatch_head_sha") == f"{new_sha}:none"

    assert len(entry.get("orphan_redispatch_at", [])) == 1

    escalated_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 0


def test_orphan_sweep_redispatch_cap_resets_on_stranded_local_commits(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    from charlie_work.paths import resolved_layout
    from charlie_work.worktree import worktree_path_for_branch

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    branch = "agent/issue-1243-test"
    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    wt_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    wt_path.mkdir(parents=True, exist_ok=True)
    for args in (
        ["git", "init", "--initial-branch", branch],
        ["git", "config", "user.email", "test@example.test"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(args, cwd=wt_path, check=True, capture_output=True, text=True)
    (wt_path / "work.txt").write_text("stranded\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "work.txt"], cwd=wt_path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "stranded work"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )
    local_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    remote_sha = "feedfeedfeed"
    base_time = datetime.now(UTC)
    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": base_time.isoformat().replace("+00:00", "Z"),
        "branch_name": branch,
        "orphan_redispatch_head_sha": f"{remote_sha}:0000000000000000",
        "orphan_redispatch_at": [
            (base_time - timedelta(minutes=i * 10)).isoformat().replace("+00:00", "Z")
            for i in range(4)
        ],
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR(repo_root=tmp_path)
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=remote_sha),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    st = load_state(paths.state_file)
    entry = st["issues"]["1243"]

    assert entry.get("status") == "dispatched"
    assert entry.get("escalation_reason") is None

    assert entry.get("orphan_redispatch_head_sha") == f"{remote_sha}:{local_sha}"

    assert len(entry.get("orphan_redispatch_at", [])) == 1

    escalated_events = [
        e for e in st.get("events", []) if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 0


def test_orphan_sweep_redispatch_cap_dedupes_repeated_observation(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1243"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2026-08-14T00:00:00Z",
    }
    save_state(paths.state_file, state)

    class FakeGitHubNoPR(FakeGitHub):
        def pr_list(self):
            return []

    fake_gh = FakeGitHubNoPR()
    fake_gh.issues = [
        {
            "number": 1243,
            "title": "test issue",
            "url": "https://example.test/issues/1243",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    def _run_sweep(monkeypatch) -> None:
        with host_probe(monkeypatch, alive=False):
            _detect_and_handle_orphaned_workers(
                sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
            )

    for pass_number in range(1, 6):
        _run_sweep(monkeypatch=monkeypatch)
        st = load_state(paths.state_file)
        entry = st["issues"]["1243"]
        assert entry.get("status") == "dispatched", f"must not escalate on pass {pass_number}"
        assert entry.get("escalation_reason") is None
        assert len(entry.get("orphan_redispatch_at", [])) == 1, (
            f"orphan_redispatch_at must stay at 1 entry on pass {pass_number}"
        )
        assert entry.get("orphan_redispatch_counted_dispatch") == "2026-08-14T00:00:00Z:99999"
        fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    escalated_events = [
        e
        for e in load_state(paths.state_file).get("events", [])
        if e.get("kind") == "orphan_sweep_redispatch_escalated"
    ]
    assert len(escalated_events) == 0
