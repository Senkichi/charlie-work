from __future__ import annotations

import subprocess
import sys
from pathlib import Path
import pytest
from _fakes_github import FakeGitHub
from _helpers import _init_git_repo
from _rework_dispatch_fixtures import (
    _init_repo_with_remote_inline,
    _rework_launch_at_redispatch_cap_app,
    _wg,
)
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
    state_lock,
)
from charlie_work.workflow import OrchestratorApp


def test_dispatch_rework_escalates_after_repeated_failures(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    for i in range(2):
        result = app.dispatch_rework()
        assert result.ok is False
        assert result.data["failed_count"] == 1
        state = load_state(paths.state_file)
        assert state["issues"]["123"]["status"] == "rework_requested"
        assert len(state["issues"]["123"].get("redispatch_at", [])) == i + 1

    result = app.dispatch_rework()
    assert result.ok is False
    assert result.data["failed_count"] == 1
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "redispatch_cap_exceeded"
    assert len(state["issues"]["123"]["redispatch_at"]) == 3
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert (123, config.labels.needs_rework) in fake_gh.labels_removed


def test_dispatch_rework_deterministic_failure_kind_escalates_immediately(
    tmp_path: Path, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=3, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="rework branch conflicts with origin/main",
                failure_kind="rework_branch_conflict",
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()
    assert result.ok is False

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "rework_branch_conflict"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_dispatch_rework_no_op_rework_cap_escalates(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 in result.data.get("no_op_rework_escalated", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "redispatch_cap_exceeded"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_dispatch_rework_worker_deaths_dont_count_as_no_op(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
            "worker_death_at": [now_iso, now_iso],
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 not in result.data.get("no_op_rework_escalated", [])
    assert 123 in result.data.get("worker_death_escalated", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worker_death_loop"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_dispatch_rework_mixed_deaths_and_no_ops_no_op_dominates(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso, now_iso],
            "worker_death_at": [now_iso],
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 in result.data.get("no_op_rework_escalated", [])
    assert 123 not in result.data.get("worker_death_escalated", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "redispatch_cap_exceeded"


def test_dispatch_rework_deaths_below_cap_still_dispatched(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
            "worker_death_at": [now_iso],
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    from charlie_work.adapters import SessionDispatchResult

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
                pid=99999,
                process_start_time=datetime.now(UTC).isoformat(),
            )
            for request in requests
        ]

    import charlie_work.adapters as adapters_module

    original = adapters_module.dispatch_sessions
    adapters_module.dispatch_sessions = fake_dispatch_sessions
    try:
        app = OrchestratorApp(tmp_path, paths, config, fake_gh)
        result = app.dispatch_rework()
    finally:
        adapters_module.dispatch_sessions = original

    assert 123 not in result.data.get("no_op_rework_escalated", [])
    assert 123 not in result.data.get("worker_death_escalated", [])
    assert result.data.get("selected_count", 0) >= 1


def test_dispatch_rework_death_loop_does_not_escalate_before_matching_redispatches(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso],
            "worker_death_at": [now_iso, now_iso, now_iso],
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    from charlie_work.adapters import SessionDispatchResult

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
                pid=99999,
                process_start_time=datetime.now(UTC).isoformat(),
            )
            for request in requests
        ]

    import charlie_work.adapters as adapters_module

    original = adapters_module.dispatch_sessions
    adapters_module.dispatch_sessions = fake_dispatch_sessions
    try:
        app = OrchestratorApp(tmp_path, paths, config, fake_gh)
        result = app.dispatch_rework()
    finally:
        adapters_module.dispatch_sessions = original

    assert result.ok is True
    assert 123 not in result.data.get("no_op_rework_escalated", [])
    assert 123 not in result.data.get("worker_death_escalated", [])
    assert result.data.get("selected_count", 0) >= 1


def test_dispatch_rework_worker_death_loop_includes_stranded_commits(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from charlie_work.paths import resolved_layout
    from charlie_work.worktree import worktree_path_for_branch

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", "agent/issue-123-fix-search"])
    pr_head_sha = run(["git", "rev-parse", "main"]).stdout.strip()

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    layout = resolved_layout(config, repo_root)
    wt_path = worktree_path_for_branch(repo_root, "agent/issue-123-fix-search", layout.worktrees)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "worktree", "add", str(wt_path), "agent/issue-123-fix-search"])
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

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.repo_root = repo_root
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
            self.prs[0]["headRefOid"] = pr_head_sha

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
            "worker_death_at": [now_iso, now_iso],
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": pr_head_sha,
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(repo_root, paths, config, fake_gh)

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 in result.data.get("worker_death_escalated", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worker_death_loop"
    assert state["issues"]["123"]["stranded_commits"] == 1


def test_dispatch_rework_death_loop_salvages_stranded_commits(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from charlie_work.paths import resolved_layout
    from charlie_work.worktree import push_branch, worktree_path_for_branch

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-123-fix-search"

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", branch])
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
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

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.repo_root = repo_root
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
            self.prs[0]["headRefOid"] = pr_head_sha

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
            "worker_death_at": [now_iso, now_iso],
            "branch_name": branch,
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": pr_head_sha,
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(repo_root, paths, config, fake_gh)

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 in result.data.get("salvaged_to_review", [])
    assert 123 not in result.data.get("worker_death_escalated", [])

    remote_sha = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=remote,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == local_tip

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] != "escalated"
    assert len(state["issues"]["123"].get("worker_death_at", [])) == 2

    events = state.get("events", [])
    salvage_events = [e for e in events if e.get("kind") == "rework_stranded_commits_salvaged"]
    assert len(salvage_events) >= 1


def test_dispatch_rework_death_loop_empty_death_still_escalates(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from charlie_work.paths import resolved_layout
    from charlie_work.worktree import push_branch, worktree_path_for_branch

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-123-fix-search"

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", branch])
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    layout = resolved_layout(config, repo_root)
    wt_path = worktree_path_for_branch(repo_root, branch, layout.worktrees)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "worktree", "add", str(wt_path), branch])

    ok, error = push_branch(repo_root, branch, worktree_path=wt_path)
    assert ok, error
    pr_head_sha = run(["git", "rev-parse", branch]).stdout.strip()

    paths = runtime_paths(repo_root, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.repo_root = repo_root
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
            self.prs[0]["headRefOid"] = pr_head_sha

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
            "worker_death_at": [now_iso, now_iso],
            "branch_name": branch,
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": pr_head_sha,
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(repo_root, paths, config, fake_gh)

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 in result.data.get("worker_death_escalated", [])
    assert 123 not in result.data.get("salvaged_to_review", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worker_death_loop"


def test_rework_cap_escalates_to_operator_queue(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.pr_head_shas[456] = "sha-1"
    first = app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "sha-2"
    second = app.record_review(
        456, "request_changes", summary="fix B", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "sha-3"
    third = app.record_review(
        456, "request_changes", summary="fix C", verdict_provenance="fresh_llm_review"
    )

    assert first.data["escalated"] is False and first.data["rework_path"]
    assert second.data["escalated"] is False and second.data["rework_path"]
    assert third.data["escalated"] is True
    assert third.data["rework_path"] is None
    assert fake_gh.labels_added.count((123, "agent:needs-rework")) == 2
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_rework_cap_survives_event_log_truncation(tmp_path: Path) -> None:
    from charlie_work.state import append_event as _append

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.pr_head_shas[456] = "sha-1"
    app.record_review(456, "request_changes", summary="a", verdict_provenance="fresh_llm_review")

    fake_gh.pr_head_shas[456] = "sha-2"
    app.record_review(456, "request_changes", summary="b", verdict_provenance="fresh_llm_review")

    state = load_state(paths.state_file)
    for i in range(300):
        state = _append(state, "review_packet", {"pr_number": 90000 + i}, max_size=200)
    save_state(paths.state_file, state)
    assert not any(
        e.get("kind") == "record_review" for e in load_state(paths.state_file)["events"]
    )

    fake_gh.pr_head_shas[456] = "sha-3"
    third = app.record_review(
        456, "request_changes", summary="c", verdict_provenance="fresh_llm_review"
    )

    assert third.data["escalated"] is True
    assert third.data["rework_path"] is None
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_dispatch_rework_jc1320_timeline_no_op_reset_avoids_false_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    import charlie_work.workflow as workflow_module
    from charlie_work.dispatch_selection import (
        _windowed_redispatch_at,
        _windowed_worker_death_at,
    )
    from charlie_work.host.clock import format_utc
    from charlie_work.janitor import _calculate_patch_id

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(
            enabled=True,
            max_auto_redispatch=2,
            redispatch_window_minutes=240,
            stall_minutes=20,
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    skew = timedelta()

    def ts() -> str:
        return (datetime.now(UTC) + skew).isoformat().replace("+00:00", "Z")

    def step() -> None:
        nonlocal skew
        skew += timedelta(seconds=2)

    monkeypatch.setattr(workflow_module, "utc_now", lambda: format_utc(datetime.now(UTC) + skew))

    paths.root.mkdir(parents=True, exist_ok=True)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "dispatched_at": ts(),
            "redispatch_at": [ts()],
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"]["456"] = {"reviewed_head_sha": None}
        save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    assert len(state["issues"]["123"].get("worker_death_at", [])) == 1

    step()

    diff_round1 = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+r1"
    fake_gh.pr_head_shas[456] = "sha-1"
    fake_gh.prs[0]["headRefOid"] = "sha-1"
    fake_gh.diffs[456] = diff_round1
    result = app.record_review(
        456,
        "request_changes",
        summary="round 1: progress, more needed",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    assert result.data["escalated"] is False

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["status"] == "rework_requested"
    assert entry.get("no_op_checkpoint_at") is not None
    window_minutes = config.watchdog.redispatch_window_minutes
    assert _windowed_redispatch_at(entry, window_minutes=window_minutes) == []
    assert _windowed_worker_death_at(entry, window_minutes=window_minutes) == []

    step()

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["redispatch_at"] = state["issues"]["123"].get(
            "redispatch_at", []
        ) + [ts()]
        save_state(paths.state_file, state)

    step()

    diff_round2 = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+r2"
    assert _calculate_patch_id(diff_round2) != _calculate_patch_id(diff_round1)
    fake_gh.pr_head_shas[456] = "sha-2"
    fake_gh.prs[0]["headRefOid"] = "sha-2"
    fake_gh.diffs[456] = diff_round2
    result = app.record_review(
        456,
        "request_changes",
        summary="round 2: almost done",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True
    assert result.data["escalated"] is False

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert _windowed_redispatch_at(entry, window_minutes=window_minutes) == []
    assert _windowed_worker_death_at(entry, window_minutes=window_minutes) == []

    step()

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["redispatch_at"] = state["issues"]["123"].get(
            "redispatch_at", []
        ) + [ts()]
        save_state(paths.state_file, state)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    from charlie_work.adapters import SessionDispatchResult

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
                pid=99999,
                process_start_time=datetime.now(UTC).isoformat(),
            )
            for request in requests
        ]

    import charlie_work.adapters as adapters_module

    original = adapters_module.dispatch_sessions
    adapters_module.dispatch_sessions = fake_dispatch_sessions
    try:
        result = app.dispatch_rework()
    finally:
        adapters_module.dispatch_sessions = original

    assert 123 not in result.data.get("no_op_rework_escalated", [])
    assert 123 not in result.data.get("worker_death_escalated", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] != "escalated"


def test_dispatch_rework_no_op_reset_does_not_mask_genuine_stagnation(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456, "request_changes", summary="needs work", verdict_provenance="fresh_llm_review"
    )
    assert result.ok is True

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["redispatch_at"] = [now_iso, now_iso]
        save_state(paths.state_file, state)

    result = app.record_review(
        456, "request_changes", summary="still not fixed", verdict_provenance="fresh_llm_review"
    )
    assert result.ok is True

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["redispatch_at"] == [now_iso, now_iso]

    result = app.dispatch_rework()
    assert result.ok is True
    assert 123 in result.data.get("no_op_rework_escalated", [])

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "redispatch_cap_exceeded"


def test_dispatch_rework_launch_at_redispatch_cap_keeps_launched_worker_entry(
    tmp_path: Path, fake_host
) -> None:
    app, launcher = _rework_launch_at_redispatch_cap_app(
        tmp_path, fake_host, pid=4242, process_start_time=1764000000.5
    )

    app.dispatch_rework()

    request = launcher.calls[0][4][0]
    issue = load_state(app.paths.state_file)["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "redispatch_cap_exceeded"
    assert len(issue["redispatch_at"]) == 3
    assert (issue["worker_pid"], issue["worker_process_start_time"]) == (4242, 1764000000.5)
    assert issue["branch_name"] == request.branch_name
    assert issue["prompt_path"] == str(request.prompt_path)
