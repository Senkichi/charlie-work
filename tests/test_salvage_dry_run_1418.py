from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from _fakes_github import FakeGitHub
from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig, WorkerRoleConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _init_repo_with_remote_inline(tmp_path: Path) -> tuple[Path, Path]:
    temp_repo = tmp_path / "remote-temp"
    temp_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    (temp_repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    )

    remote = tmp_path / "remote"
    subprocess.run(
        ["git", "clone", "--bare", str(temp_repo), str(remote)],
        check=True,
        capture_output=True,
        text=True,
    )
    shutil.rmtree(temp_repo, ignore_errors=True)

    repo_root = tmp_path / "repo"
    subprocess.run(
        ["git", "clone", str(remote), str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return remote, repo_root


def test_reap_restore_rework_requested_salvage_threads_dry_run(tmp_path: Path) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.paths import resolved_layout
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.worker import WorkerView
    from charlie_work.workflow import _reap_restore_rework_requested
    from charlie_work.worktree import SalvagePushResult, worktree_path_for_branch

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-1418-reap-dry-run"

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

    from charlie_work.worktree import push_branch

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

    salvage_calls: list[dict[str, object]] = []

    def fake_salvage(repo_root, branch, worktree_path, *, base_ref="", dry_run=False):
        salvage_calls.append({"branch": branch, "base_ref": base_ref, "dry_run": dry_run})
        return SalvagePushResult(pushed=False, skip_reason="dry_run_fake")

    import charlie_work.dead_worker_sweep.effects_rework as reap_module

    with patch.object(reap_module, "salvage_push_stranded_commits", fake_salvage):
        _reap_restore_rework_requested(
            paths.state_file,
            fake_gh,
            config,
            open_prs_by_issue,
            worker,
            failure_kind="worker_died",
            repo_root=repo_root,
            write_gate=_wg(paths.state_file, dry_run=True),
        )

    assert len(salvage_calls) == 1, salvage_calls
    assert salvage_calls[0]["dry_run"] is True, salvage_calls[0]

    remote_sha = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=remote,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == pr_head_sha, (
        f"dry-run salvage issued a real push: remote {remote_sha} != {pr_head_sha}"
    )


def test_salvage_rework_stranded_commits_threads_dry_run(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from charlie_work.paths import resolved_layout
    from charlie_work.worktree import (
        SalvagePushResult,
        push_branch,
        worktree_path_for_branch,
    )

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-1418-rework-dry-run"

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", branch])
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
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

    app = OrchestratorApp(repo_root, paths, config, fake_gh, dry_run=True)

    issue_entry = {
        "number": 123,
        "status": "rework_requested",
        "branch_name": branch,
    }
    pr_data = fake_gh.prs[0]

    salvage_calls: list[dict[str, object]] = []

    def fake_salvage(repo_root, branch, worktree_path, *, base_ref="", dry_run=False):
        salvage_calls.append({"branch": branch, "base_ref": base_ref, "dry_run": dry_run})
        return SalvagePushResult(pushed=False, skip_reason="dry_run_fake")

    import charlie_work.workflow as workflow_module

    with patch.object(workflow_module, "salvage_push_stranded_commits", fake_salvage):
        result = app._salvage_rework_stranded_commits(123, pr_data, issue_entry)

    assert result is False
    assert len(salvage_calls) == 1, salvage_calls
    assert salvage_calls[0]["dry_run"] is True, salvage_calls[0]

    remote_sha = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=remote,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == pr_head_sha, (
        f"dry-run salvage issued a real push: remote {remote_sha} != {pr_head_sha}"
    )


def test_push_branch_and_salvage_dry_run_no_mock_exercises_short_circuit(
    tmp_path: Path,
) -> None:
    from charlie_work.worktree import SalvagePushResult, push_branch, salvage_push_stranded_commits

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-1418-direct-dry-run"

    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )

    run(["git", "branch", branch])
    run(["git", "worktree", "add", str(tmp_path / "wt"), branch])
    wt_path = tmp_path / "wt"

    (wt_path / "feature.txt").write_text("feature\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "feature.txt"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "stranded commit, never pushed"],
        cwd=wt_path,
        check=True,
        capture_output=True,
        text=True,
    )
    local_tip = run(["git", "rev-parse", branch]).stdout.strip()

    def _remote_refs() -> str:
        return subprocess.run(
            ["git", "show-ref"],
            cwd=remote,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    show_ref_before = _remote_refs()
    assert branch not in show_ref_before

    ok, error = push_branch(repo_root, branch, worktree_path=wt_path, dry_run=True)

    assert ok is True
    assert error is None

    show_ref_after = _remote_refs()
    assert branch not in show_ref_after

    result = salvage_push_stranded_commits(repo_root, branch, wt_path, dry_run=True)

    assert isinstance(result, SalvagePushResult)
    assert result.pushed is True
    assert result.error is None
    assert result.new_remote_sha == local_tip
    assert result.commit_count is not None and result.commit_count >= 1

    show_ref_final = _remote_refs()
    assert branch not in show_ref_final


def test_salvage_rework_stranded_commits_dry_run_no_mock_end_to_end(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from charlie_work.paths import resolved_layout
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.worktree import push_branch, worktree_path_for_branch

    remote, repo_root = _init_repo_with_remote_inline(tmp_path)
    branch = "agent/issue-1418-e2e-dry-run"

    run = lambda args: subprocess.run(  # noqa: E731
        args,
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )

    run(["git", "branch", branch])
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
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

    app = OrchestratorApp(repo_root, paths, config, fake_gh, dry_run=True)

    issue_entry = {
        "number": 123,
        "status": "rework_requested",
        "branch_name": branch,
    }
    pr_data = fake_gh.prs[0]

    result = app._salvage_rework_stranded_commits(123, pr_data, issue_entry)

    assert result is True

    remote_sha = subprocess.run(
        ["git", "rev-parse", branch],
        cwd=remote,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_sha == pr_head_sha, (
        f"dry-run salvage issued a real push: remote {remote_sha} != {pr_head_sha}"
    )
