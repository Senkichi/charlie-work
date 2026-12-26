from __future__ import annotations

from pathlib import Path
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from _host_fixtures import host_probe
from charlie_work.config import WorkerRoleConfig


def test_orphaned_worker_pushed_branch_opens_pr(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    remote_repo = tmp_path / "remote"
    remote_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", str(remote_repo)], check=True, capture_output=True, text=True
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    for cmd in (
        ["git", "config", "user.email", "test@example.test"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_repo)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )

    branch = "agent/issue-935-workers-push-a-finished-branch-but-cannot-open-t"
    subprocess.run(
        ["git", "checkout", "-b", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "fix.txt").write_text("fix\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "fix.txt"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "fix"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "main"], cwd=repo_root, check=True, capture_output=True, text=True
    )

    state = load_state(paths.state_file)
    state["issues"]["935"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    in_progress = config.labels.in_progress
    pr_open = config.labels.pr_open

    class FakeGitHubForPushedBranch(FakeGitHub):
        def __init__(self) -> None:
            super().__init__(repo_root=repo_root, dry_run=False)
            self.issues = [
                {
                    "number": 935,
                    "title": "Workers push a finished branch but cannot open the PR",
                    "url": "https://example.test/issues/935",
                    "body": "Workers cannot open PRs because gh is unauthenticated.",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = []
            self.pr_create_return = 9001

        def pr_list(self):
            return []

    fake_gh = FakeGitHubForPushedBranch()
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["935"]
    assert entry.get("status") == PASSIVE_OPEN_STATUS
    assert entry.get("pr_number") == 9001

    events = state.get("events", [])
    open_pr_events = [e for e in events if e.get("kind") == "orphaned_worker_opened_pr"]
    assert len(open_pr_events) == 1
    assert open_pr_events[0]["payload"]["reason"] == "dead_worker_branch_pushed_no_pr"
    assert open_pr_events[0]["payload"]["pr_number"] == 9001
    assert open_pr_events[0]["payload"]["branch_name"] == branch
    assert open_pr_events[0]["payload"]["worker_reported"] is False
    assert [e for e in events if e.get("kind") == "worker_handoff_pr_opened"] == []

    assert len(fake_gh.prs_created) == 1
    assert fake_gh.prs_created[0]["head"] == branch
    assert (935, in_progress) in fake_gh.labels_removed
    assert (935, pr_open) in fake_gh.labels_added


def test_orphaned_worker_pushed_branch_uses_worker_drafted_pr_content(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.process_utils import (
        worker_terminal_status_path,
        write_worker_terminal_status,
    )
    from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    remote_repo = tmp_path / "remote"
    remote_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", str(remote_repo)], check=True, capture_output=True, text=True
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    for cmd in (
        ["git", "config", "user.email", "test@example.test"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_repo)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )

    branch = "agent/issue-935-workers-push-a-finished-branch-but-cannot-open-t"
    subprocess.run(
        ["git", "checkout", "-b", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "fix.txt").write_text("fix\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "fix.txt"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "fix"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "main"], cwd=repo_root, check=True, capture_output=True, text=True
    )

    state = load_state(paths.state_file)
    state["issues"]["935"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    terminal_path = worker_terminal_status_path(sessions_dir, 935, "claude")
    drafted_body = (
        "Closes #935\n\nRan `pytest tests/test_fix.py` -- 1 passed.\nNo risks identified."
    )
    write_worker_terminal_status(
        terminal_path,
        pid=1234,
        exit_code=0,
        started_at="2026-07-30T00:00:00Z",
        ended_at="2026-07-30T00:05:00Z",
        duration_seconds=300.0,
        worker_outcome={
            "push_succeeded": True,
            "pr_created": False,
            "pr_title": "fix: workers push a finished branch but cannot open the PR",
            "pr_body": drafted_body,
        },
    )

    in_progress = config.labels.in_progress
    pr_open = config.labels.pr_open

    class FakeGitHubForPushedBranch(FakeGitHub):
        def __init__(self) -> None:
            super().__init__(repo_root=repo_root, dry_run=False)
            self.issues = [
                {
                    "number": 935,
                    "title": "Workers push a finished branch but cannot open the PR",
                    "url": "https://example.test/issues/935",
                    "body": "Workers cannot open PRs because gh is unauthenticated.",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = []
            self.pr_create_return = 9001

        def pr_list(self):
            return []

    fake_gh = FakeGitHubForPushedBranch()

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["935"]
    assert entry.get("status") == PASSIVE_OPEN_STATUS
    assert entry.get("pr_number") == 9001
    assert entry.get("branch_name") == branch

    assert len(fake_gh.prs_created) == 1
    created = fake_gh.prs_created[0]
    assert created["head"] == branch
    assert created["title"] == "fix: workers push a finished branch but cannot open the PR"
    assert created["body"] == drafted_body
    assert "Salvaged work for" not in created["title"]
    assert "Salvaged by the orchestrator" not in created["body"]
    assert (935, in_progress) in fake_gh.labels_removed
    assert (935, pr_open) in fake_gh.labels_added

    events = state.get("events", [])
    handoff_events = [e for e in events if e.get("kind") == "worker_handoff_pr_opened"]
    assert len(handoff_events) == 1
    payload = handoff_events[0]["payload"]
    assert payload["reason"] == "worker_handoff_clean_exit"
    assert payload["worker_reported"] is True
    assert payload["pr_number"] == 9001
    assert [e for e in events if e.get("kind") == "orphaned_worker_opened_pr"] == []

    assert "worker_death_at" not in entry
    assert "orphan_redispatch_at" not in entry
    assert "orphan_redispatch_head_sha" not in entry
    assert "orphan_redispatch_counted_dispatch" not in entry


def test_orphaned_worker_reported_push_pr_create_failed_emits_distinct_drift(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.process_utils import (
        worker_terminal_status_path,
        write_worker_terminal_status,
    )
    from charlie_work.state import load_state, save_state
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    remote_repo = tmp_path / "remote"
    remote_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", str(remote_repo)], check=True, capture_output=True, text=True
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    for cmd in (
        ["git", "config", "user.email", "test@example.test"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_repo)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )

    branch = "agent/issue-935-workers-push-a-finished-branch-but-cannot-open-t"
    subprocess.run(
        ["git", "checkout", "-b", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "fix.txt").write_text("fix\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "fix.txt"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "fix"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "main"], cwd=repo_root, check=True, capture_output=True, text=True
    )

    state = load_state(paths.state_file)
    state["issues"]["935"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    terminal_path = worker_terminal_status_path(sessions_dir, 935, "claude")
    write_worker_terminal_status(
        terminal_path,
        pid=1234,
        exit_code=0,
        started_at="2026-07-30T00:00:00Z",
        ended_at="2026-07-30T00:05:00Z",
        duration_seconds=300.0,
        worker_outcome={
            "push_succeeded": True,
            "pr_created": False,
            "error": "gh unauthenticated",
        },
    )

    in_progress = config.labels.in_progress

    class FakeGitHubForFailedPr(FakeGitHub):
        def __init__(self) -> None:
            super().__init__(repo_root=repo_root, dry_run=False)
            self.issues = [
                {
                    "number": 935,
                    "title": "Workers push a finished branch but cannot open the PR",
                    "url": "https://example.test/issues/935",
                    "body": "Workers cannot open PRs because gh is unauthenticated.",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = []
            self.pr_create_return = None

        def pr_list(self):
            return []

    fake_gh = FakeGitHubForFailedPr()

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["935"]
    assert entry.get("status") == "dispatched"
    assert "pr_number" not in entry

    events = state.get("events", [])
    drift_events = [e for e in events if e.get("kind") == "pr_create_failed_branch_stranded"]
    assert len(drift_events) == 1
    assert drift_events[0]["payload"]["reason"] == "dead_worker_branch_pushed_pr_create_failed"
    assert drift_events[0]["payload"]["pr_create_error"] is not None
    assert drift_events[0]["payload"]["worker_reported"] is True
    assert drift_events[0]["payload"]["branch_name"] == branch

    no_pr_events = [
        e
        for e in events
        if e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_no_open_pr"
    ]
    assert not no_pr_events


def test_orphaned_worker_pr_create_failed_stranded_drift_dedups_on_repeat_sweep(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess

    from charlie_work.config import DevinConfig, OrchestratorConfig, WatchdogConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.process_utils import (
        worker_terminal_status_path,
        write_worker_terminal_status,
    )
    from charlie_work.state import load_state, save_state
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    remote_repo = tmp_path / "remote"
    remote_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", str(remote_repo)], check=True, capture_output=True, text=True
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(repo_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    for cmd in (
        ["git", "config", "user.email", "test@example.test"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(cmd, cwd=repo_root, check=True, capture_output=True, text=True)
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_repo)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )

    branch = "agent/issue-935-workers-push-a-finished-branch-but-cannot-open-t"
    subprocess.run(
        ["git", "checkout", "-b", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_root / "fix.txt").write_text("fix\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "fix.txt"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "commit", "-m", "fix"], cwd=repo_root, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "push", "-u", "origin", branch],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "main"], cwd=repo_root, check=True, capture_output=True, text=True
    )

    state = load_state(paths.state_file)
    state["issues"]["935"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
        "branch_name": branch,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    terminal_path = worker_terminal_status_path(sessions_dir, 935, "claude")
    write_worker_terminal_status(
        terminal_path,
        pid=1234,
        exit_code=0,
        started_at="2026-07-30T00:00:00Z",
        ended_at="2026-07-30T00:05:00Z",
        duration_seconds=300.0,
        worker_outcome={
            "push_succeeded": True,
            "pr_created": False,
            "error": "gh unauthenticated",
        },
    )

    in_progress = config.labels.in_progress

    class FakeGitHubForFailedPr(FakeGitHub):
        def __init__(self) -> None:
            super().__init__(repo_root=repo_root, dry_run=False)
            self.issues = [
                {
                    "number": 935,
                    "title": "Workers push a finished branch but cannot open the PR",
                    "url": "https://example.test/issues/935",
                    "body": "Workers cannot open PRs because gh is unauthenticated.",
                    "labels": [{"name": in_progress}],
                    "state": "OPEN",
                }
            ]
            self.prs = []
            self.pr_create_return = None

        def pr_list(self):
            return []

    fake_gh = FakeGitHubForFailedPr()

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["935"]
    assert entry.get("status") == "dispatched"
    assert "orphan_drift_fingerprint" in entry

    events = state.get("events", [])
    drift_events = [e for e in events if e.get("kind") == "pr_create_failed_branch_stranded"]
    assert len(drift_events) == 1, (
        f"expected exactly one pr_create_failed_branch_stranded event across two "
        f"sweep passes within the same fingerprint window, got {len(drift_events)}"
    )
    assert drift_events[0]["payload"]["reason"] == "dead_worker_branch_pushed_pr_create_failed"
    assert drift_events[0]["payload"]["branch_name"] == branch

    state = load_state(paths.state_file)
    state["issues"]["935"].pop("orphan_drift_fingerprint", None)
    save_state(paths.state_file, state)

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    events = state.get("events", [])
    drift_events = [e for e in events if e.get("kind") == "pr_create_failed_branch_stranded"]
    assert len(drift_events) == 2, (
        f"expected a second pr_create_failed_branch_stranded event once the "
        f"fingerprint was cleared (proving the sweep re-reaches the emit site "
        f"and the first assertion's count==1 was real dedup, not an unrelated "
        f"early exit), got {len(drift_events)}"
    )
    assert drift_events[1]["payload"]["branch_name"] == branch
