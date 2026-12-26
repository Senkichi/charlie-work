from __future__ import annotations

import json
import sys
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
import pytest
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _blocked_env_timestamps,
)
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.host.fakes import FakeProcessProbe, FakeWorkerLauncher
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp


def test_dispatch_rework_worktree_unsafe_local_commits_escalates_as_judgment(
    tmp_path: Path, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult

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

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="launch failed: worktree contains local commits",
                failure_kind="worktree_unsafe_local_commits",
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()
    assert result.ok is False
    assert result.data["failed_count"] == 1
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worktree_unsafe_local_commits"
    assert state["issues"]["123"]["reason_class"] == "judgment"
    assert len(state["issues"]["123"]["redispatch_at"]) == 1
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added
    assert (123, config.labels.needs_rework) in fake_gh.labels_removed


def test_dispatch_rework_worktree_unsafe_preserves_conflict_rework_attempts(
    tmp_path: Path, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.config import AutoMergeConfig, DevinConfig, WatchdogConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=3, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")

    dispatch_result = app.merge_ready(456, merge=False)
    assert dispatch_result.ok is True
    assert dispatch_result.data["merge_conflict"] is True

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    prompt_path = paths.prs / "pr-456" / "rework-prompt.md"
    assert prompt_path.exists()

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="worktree is unsafe to reuse",
                failure_kind="worktree_unsafe_shim_dirt",
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()
    assert result.ok is False

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worktree_unsafe_shim_dirt"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added

    assert state["prs"]["456"]["conflict_rework_attempts"] == 1


def test_dispatch_rework_worktree_foreign_writer_does_not_increment_redispatch(
    tmp_path: Path, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult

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

    blocking_error = (
        "worktree C:\\repos\\jc-wt-886 is a foreign checkout the "
        "orchestrator did not create; refusing to adopt it"
    )

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error=blocking_error,
                failure_kind="worktree_foreign_writer",
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()
    assert result.ok is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["issues"]["123"].get("redispatch_at") is None
    assert len(state["issues"]["123"].get("blocked_environment_at", [])) == 1

    result = app.dispatch_rework()
    assert result.ok is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["issues"]["123"].get("redispatch_at") is None
    assert len(state["issues"]["123"].get("blocked_environment_at", [])) == 2

    result = app.dispatch_rework()
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "dispatch_blocked_environment"
    assert state["issues"]["123"].get("redispatch_at") is None
    assert len(state["issues"]["123"]["blocked_environment_at"]) == 2
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_dispatch_rework_worktree_foreign_writer_redispatch_unchanged(
    tmp_path: Path, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult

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

    def fake_blocked(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="foreign checkout",
                failure_kind="worktree_foreign_writer",
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_blocked]))
    app.dispatch_rework()
    state = load_state(paths.state_file)
    assert state["issues"]["123"].get("redispatch_at") is None
    assert len(state["issues"]["123"].get("blocked_environment_at", [])) == 1

    def fake_generic(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="git worktree add failed",
                failure_kind=None,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_generic]))
    result = app.dispatch_rework()
    assert result.ok is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert len(state["issues"]["123"]["redispatch_at"]) == 1


def test_dispatch_rework_blocked_environment_reap_resets_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.config import WRITER_MARKER_FILENAME
    from charlie_work.worktree import worktree_path_for_branch

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(
            max_auto_redispatch=0, redispatch_window_minutes=240, max_foreign_writer_reaps=2
        ),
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
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    branch_pre = str(fake_gh.prs[0]["headRefName"])
    wt_path_pre = worktree_path_for_branch(tmp_path, branch_pre, app._layout.worktrees)
    wt_path_pre.mkdir(parents=True, exist_ok=True)
    marker = {
        "pid": 1234,
        "session_id": "foreign-session",
        "started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        "kind": "worker",
        "process_start_time": 1234567890.0,
    }
    (wt_path_pre / WRITER_MARKER_FILENAME).write_text(json.dumps(marker), encoding="utf-8")

    fake_host(probe=FakeProcessProbe({1234: None}))
    monkeypatch.setattr(
        "charlie_work.workflow._reap_idle_foreign_writer",
        lambda worktree_path, marker, _config, _sessions_dir=None, **_kw: True,
    )

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="worktree has a live foreign writer",
                failure_kind="worktree_foreign_writer",
                pid=1234,
                worktree_path=str(wt_path_pre),
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    result = app.dispatch_rework()
    assert result.ok is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["issues"]["123"]["blocked_environment_at"] == []
    assert len(state["issues"]["123"].get("foreign_writer_reaps", [])) == 2


def test_dispatch_rework_pre_escalation_safety_net_reaps_foreign_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.config import WRITER_MARKER_FILENAME
    from charlie_work.worktree import worktree_path_for_branch

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(
            max_auto_redispatch=2, redispatch_window_minutes=240, max_foreign_writer_reaps=2
        ),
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
            "blocked_environment_at": _blocked_env_timestamps(2),
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    branch_pre = str(fake_gh.prs[0]["headRefName"])
    wt_path_pre = worktree_path_for_branch(tmp_path, branch_pre, app._layout.worktrees)
    wt_path_pre.mkdir(parents=True, exist_ok=True)
    marker = {
        "pid": 1234,
        "session_id": "foreign-session",
        "started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        "kind": "worker",
        "process_start_time": 1234567890.0,
    }
    (wt_path_pre / WRITER_MARKER_FILENAME).write_text(json.dumps(marker), encoding="utf-8")

    fake_host(probe=FakeProcessProbe({1234: None}))
    reap_calls: list[int] = []

    def _fake_reap(worktree_path, marker, _config, _sessions_dir=None, **_kw):
        reap_calls.append(marker["pid"])
        return True

    monkeypatch.setattr("charlie_work.workflow._reap_idle_foreign_writer", _fake_reap)

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=True,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))

    app.dispatch_rework()

    assert reap_calls == [1234]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] != "escalated"
    assert state["issues"]["123"]["blocked_environment_at"] == []
    assert len(state["issues"]["123"].get("foreign_writer_reaps", [])) == 1


def test_dispatch_rework_pre_filter_own_live_session_not_reaped_escalated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    from charlie_work.config import WRITER_MARKER_FILENAME
    from charlie_work.post_mortem import RealActivityProbe
    from charlie_work.worktree import (
        read_worktree_marker,
        worktree_path_for_branch,
    )

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)"),
        ),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(
            max_auto_redispatch=2,
            redispatch_window_minutes=240,
            max_foreign_writer_reaps=2,
        ),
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
            "blocked_environment_at": _blocked_env_timestamps(2),
        }
        save_state(paths.state_file, state)

    fake_gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    branch_pre = str(fake_gh.prs[0]["headRefName"])
    wt_path_pre = worktree_path_for_branch(tmp_path, branch_pre, app._layout.worktrees)
    wt_path_pre.mkdir(parents=True, exist_ok=True)
    marker = {
        "pid": 1234,
        "session_id": "owned-session",
        "started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        "kind": "worker",
        "process_start_time": 1234567890.0,
    }
    (wt_path_pre / WRITER_MARKER_FILENAME).write_text(json.dumps(marker), encoding="utf-8")

    sessions_dir = app._layout.sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "issue-123.json").write_text(
        json.dumps({"session_id": "owned-session", "pid": 1234, "process_start_time": 1.0}),
        encoding="utf-8",
    )

    fake_host(probe=FakeProcessProbe({1234: None}))
    monkeypatch.setattr(
        "charlie_work.worktree.real_activity_for_worker",
        lambda *a, **k: RealActivityProbe(sources=()),
    )
    kill_calls: list[tuple[int, float | None]] = []
    monkeypatch.setattr(
        "charlie_work.worktree.kill_process_tree",
        lambda pid, st: kill_calls.append((pid, st)) or [pid],
    )
    monkeypatch.setattr("charlie_work.worktree.sweep_orphan_processes", lambda wt: [])
    monkeypatch.setattr("charlie_work.worktree.kill_orphan_pid", lambda pid: None)

    def _dispatch_must_not_run(_repo_root, _manifest, _results, _settings, _requests):
        raise AssertionError("dispatch must not run when the pre-filter escalates")

    fake_host(worker_launch=FakeWorkerLauncher([_dispatch_must_not_run]))

    result = app.dispatch_rework()
    assert result.ok is True
    assert result.data.get("blocked_environment_escalated") == [123]

    assert read_worktree_marker(wt_path_pre) is not None
    assert kill_calls == []

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "dispatch_blocked_environment"
    assert state["issues"]["123"].get("foreign_writer_reaps", []) == []
