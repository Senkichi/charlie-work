from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _init_repo_with_remote_inline,
    _wg,
)
from charlie_work.config import (
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.devin_shell import SessionRecord


def test_reap_restore_sets_startup_death_flag(
    tmp_path: Path,
) -> None:
    from charlie_work.config import DevinConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    now = datetime.now(UTC)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    pr_decision_dir = paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("Refusing to run in an untrusted workspace\n", encoding="utf-8")
    sidecar_path = sessions_dir / "issue-123.json"
    record = SessionRecord(
        issue_number=123,
        branch="agent/issue-123-fix-search",
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        prompt_path=str(paths.prs / "pr-456" / "rework-prompt.md"),
        command=("devin", "--prompt-file", "rework-prompt.md"),
        pid=None,
        started_at=now.isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="devin launch failed: untrusted workspace",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state["last_rework_was_startup_death"] is True
    assert pr_state["last_rework_failure_kind"] == "launch_failed"
    assert state["issues"]["123"]["status"] == "rework_requested"


def test_reap_restore_startup_death_stalled_real_pid_under_classification_delay(
    tmp_path: Path,
) -> None:
    from charlie_work.config import DevinConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.worker import WorkerView
    from charlie_work.workflow import _reap_restore_rework_requested

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    now = datetime.now(UTC)
    started_at = now - timedelta(seconds=300)
    death_at = started_at + timedelta(seconds=5)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": started_at.timestamp(),
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    pr_decision_dir = paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("Refusing to run in an untrusted workspace\n", encoding="utf-8")
    death_ts = death_at.timestamp()
    os.utime(log_path, (death_ts, death_ts))

    worker = WorkerView(
        adapter_kind="devin",
        issue_number=123,
        repo_key="",
        pid=99999,
        started_at=started_at.isoformat().replace("+00:00", "Z"),
        process_start_time=started_at.timestamp(),
        log_path=str(log_path),
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        error=None,
        failure_kind=None,
        reclaimed=None,
        branch="agent/issue-123-fix-search",
    )

    open_prs_by_issue = {
        123: [
            {
                "number": 456,
                "title": "Fix #123: search",
                "headRefName": "agent/issue-123-fix-search",
                "headRefOid": "sha-abc123",
                "state": "OPEN",
            }
        ]
    }

    _reap_restore_rework_requested(
        paths.state_file,
        fake_gh,
        config,
        open_prs_by_issue,
        worker,
        failure_kind="stalled",
        write_gate=_wg(paths.state_file),
    )

    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state["last_rework_was_startup_death"] is True
    assert pr_state["last_rework_failure_kind"] == "stalled"
    assert state["issues"]["123"]["status"] == "rework_requested"


def test_reap_restore_stalled_long_runtime_not_startup_death(
    tmp_path: Path,
) -> None:
    from charlie_work.config import DevinConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.worker import WorkerView
    from charlie_work.workflow import _reap_restore_rework_requested

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    now = datetime.now(UTC)
    started_at = now - timedelta(seconds=600)
    death_at = started_at + timedelta(seconds=200)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": started_at.timestamp(),
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    pr_decision_dir = paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("worker ran for a while then stalled\n", encoding="utf-8")
    death_ts = death_at.timestamp()
    os.utime(log_path, (death_ts, death_ts))

    worker = WorkerView(
        adapter_kind="devin",
        issue_number=123,
        repo_key="",
        pid=99999,
        started_at=started_at.isoformat().replace("+00:00", "Z"),
        process_start_time=started_at.timestamp(),
        log_path=str(log_path),
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        error=None,
        failure_kind=None,
        reclaimed=None,
        branch="agent/issue-123-fix-search",
    )

    open_prs_by_issue = {
        123: [
            {
                "number": 456,
                "title": "Fix #123: search",
                "headRefName": "agent/issue-123-fix-search",
                "headRefOid": "sha-abc123",
                "state": "OPEN",
            }
        ]
    }

    _reap_restore_rework_requested(
        paths.state_file,
        fake_gh,
        config,
        open_prs_by_issue,
        worker,
        failure_kind="stalled",
        write_gate=_wg(paths.state_file),
    )

    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state["last_rework_was_startup_death"] is False
    assert pr_state["last_rework_failure_kind"] == "stalled"


def test_reap_restore_rework_requested_salvages_stranded_commits(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import DevinConfig
    from charlie_work.paths import resolved_layout
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.worker import WorkerView
    from charlie_work.workflow import _reap_restore_rework_requested
    from charlie_work.worktree import push_branch, worktree_path_for_branch

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-123-fix-search"

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", branch])
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
        worker=WorkerRoleConfig(harness="command"),
    )
    layout = resolved_layout(config, repo_root)
    wt_path = worktree_path_for_branch(repo_root, branch, layout.worktrees)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "worktree", "add", str(wt_path), branch])

    ok, error = push_branch(repo_root, branch, worktree_path=wt_path)
    assert ok, error
    pr_head_sha = run(["git", "rev-parse", branch]).stdout.strip()

    (wt_path / "fix.txt").write_text("fixed\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "fix.txt"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "completed rework (died before push)"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )
    local_tip = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]
    fake_gh.prs[0]["headRefOid"] = pr_head_sha

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": branch,
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": pr_head_sha,
        }
        save_state(paths.state_file, state)

    pr_decision_dir = paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": pr_head_sha}),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("worker died\n", encoding="utf-8")

    worker = WorkerView(
        adapter_kind="devin",
        issue_number=123,
        repo_key="",
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        process_start_time=1234567890.0,
        log_path=str(log_path),
        worktree_path=str(wt_path),
        error=None,
        failure_kind="worker_died",
        reclaimed=None,
        branch=branch,
    )

    open_prs_by_issue = {123: [fake_gh.prs[0]]}

    _reap_restore_rework_requested(
        paths.state_file,
        fake_gh,
        config,
        open_prs_by_issue,
        worker,
        failure_kind="worker_died",
        repo_root=repo_root,
        write_gate=_wg(paths.state_file),
    )

    remote_sha = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=remote,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == local_tip

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    worker_death_at = state["issues"]["123"].get("worker_death_at", [])
    assert len(worker_death_at) == 0

    events = state.get("events", [])
    salvage_events = [e for e in events if e.get("kind") == "rework_stranded_commits_salvaged"]
    assert len(salvage_events) >= 1


def test_reap_restore_rework_requested_skips_salvage_when_status_not_dispatched(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import DevinConfig
    from charlie_work.paths import resolved_layout
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.worker import WorkerView
    from charlie_work.workflow import _reap_restore_rework_requested
    from charlie_work.worktree import push_branch, worktree_path_for_branch

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-124-fix-search"

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", branch])
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
        worker=WorkerRoleConfig(harness="command"),
    )
    layout = resolved_layout(config, repo_root)
    wt_path = worktree_path_for_branch(repo_root, branch, layout.worktrees)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "worktree", "add", str(wt_path), branch])

    ok, error = push_branch(repo_root, branch, worktree_path=wt_path)
    assert ok, error
    pr_head_sha = run(["git", "rev-parse", branch]).stdout.strip()

    (wt_path / "fix.txt").write_text("fixed\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "fix.txt"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "completed rework (died before push)"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]
    fake_gh.prs[0]["headRefOid"] = pr_head_sha

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "rework_requested",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": branch,
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": pr_head_sha,
        }
        save_state(paths.state_file, state)

    pr_decision_dir = paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": pr_head_sha}),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("worker died\n", encoding="utf-8")

    worker = WorkerView(
        adapter_kind="devin",
        issue_number=123,
        repo_key="",
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        process_start_time=1234567890.0,
        log_path=str(log_path),
        worktree_path=str(wt_path),
        error=None,
        failure_kind="worker_died",
        reclaimed=None,
        branch=branch,
    )

    open_prs_by_issue = {123: [fake_gh.prs[0]]}

    _reap_restore_rework_requested(
        paths.state_file,
        fake_gh,
        config,
        open_prs_by_issue,
        worker,
        failure_kind="worker_died",
        repo_root=repo_root,
        write_gate=_wg(paths.state_file),
    )

    remote_sha = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=remote,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == pr_head_sha, (
        f"salvage push attempted for a non-dispatched issue: "
        f"remote {remote_sha} != pr head {pr_head_sha}"
    )

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"

    events = state.get("events", [])
    salvage_events = [e for e in events if e.get("kind") == "rework_stranded_commits_salvaged"]
    assert len(salvage_events) == 0
