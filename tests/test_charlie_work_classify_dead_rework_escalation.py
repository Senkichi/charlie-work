from __future__ import annotations

import sys
from pathlib import Path
from typing import NamedTuple

import pytest
from _dead_session_fixtures import (
    _write_dead_session_sidecar,
    _make_classify_state,
)
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from _worktree_fixtures import (
    _git,
    _init_bare_remote_and_clone,
    _setup_completed_worktree,
)
from charlie_work.config import (
    OrchestratorConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.devin_shell import SessionRecord


def test_classify_dead_rework_session_deterministic_failure_kind_escalates_immediately(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import DevinConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-123-fix-search",
            "redispatch_at": [],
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
    log_path.write_text("worktree contains local work, cannot reset\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-123.json"
    record = SessionRecord(
        issue_number=123,
        branch="agent/issue-123-fix-search",
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        prompt_path=str(paths.prs / "pr-456" / "rework-prompt.md"),
        command=("devin", "--prompt-file", "rework-prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="worktree creation failed: worktree contains local work",
        failure_kind="worktree_unsafe_shim_dirt",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worktree_unsafe_shim_dirt"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added

    event_kinds = [e["kind"] for e in state["events"] if e["payload"].get("issue_number") == 123]
    assert "session_failed_escalated" in event_kinds
    assert "rework_requeued" not in event_kinds


def test_classify_dead_rework_session_worktree_unsafe_local_commits_escalates_as_judgment(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import DevinConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-123-fix-search",
            "redispatch_at": [],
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
    log_path.write_text("worktree contains local commits, cannot reset\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-123.json"
    record = SessionRecord(
        issue_number=123,
        branch="agent/issue-123-fix-search",
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        prompt_path=str(paths.prs / "pr-456" / "rework-prompt.md"),
        command=("devin", "--prompt-file", "rework-prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="worktree creation failed: worktree contains local commits",
        failure_kind="worktree_unsafe_local_commits",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worktree_unsafe_local_commits"
    assert entry["reason_class"] == "judgment"
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added

    event_kinds = [e["kind"] for e in state["events"] if e["payload"].get("issue_number") == 123]
    assert "session_failed_escalated" in event_kinds
    assert "rework_requeued" not in event_kinds


def test_classify_dead_rework_session_rework_branch_conflict_escalates_immediately(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import DevinConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.in_progress}]

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-123-conflict",
            "redispatch_at": [],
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
    log_path.write_text(
        "rework branch agent/issue-123-conflict conflicts with base origin/main; "
        "conflicted paths: file.txt\n",
        encoding="utf-8",
    )

    sidecar_path = sessions_dir / "issue-123.json"
    record = SessionRecord(
        issue_number=123,
        branch="agent/issue-123-conflict",
        worktree_path=str(tmp_path / "worktrees" / "agent-123"),
        prompt_path=str(paths.prs / "pr-456" / "rework-prompt.md"),
        command=("devin", "--prompt-file", "rework-prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="rework branch conflicts with origin/main; conflicted paths: file.txt",
        failure_kind="rework_branch_conflict",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_branch_conflict"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added

    event_kinds = [e["kind"] for e in state["events"] if e["payload"].get("issue_number") == 123]
    assert "session_failed_escalated" in event_kinds
    assert "rework_requeued" not in event_kinds


class _CompletedReworkScenario(NamedTuple):
    sessions_dir: Path
    state_file: Path
    gh: FakeGitHub
    config: OrchestratorConfig


@pytest.fixture
def _completed_rework_scenario(tmp_path: Path) -> _CompletedReworkScenario:
    import json

    from charlie_work.state import load_state, save_state, state_lock

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _git(
        repo_root,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
    )
    worktree_path, branch = _setup_completed_worktree(repo_root, 315)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 315, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 315,
            "title": "Test issue",
            "url": "https://example.test/issues/315",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = [
        {
            "number": 900,
            "title": "Fix #315",
            "headRefName": branch,
            "headRefOid": "sha-stale-snapshot",
            "isCrossRepository": False,
            "body": "Closes #315",
            "labels": [],
            "state": "OPEN",
        }
    ]

    with state_lock(state_file):
        state = load_state(state_file)
        state["issues"]["315"] = {
            "number": 315,
            "status": "dispatched",
            "branch_name": branch,
            "worker_pid": 12345,
            "worker_process_start_time": 1111111111.0,
        }
        state["prs"]["900"] = {
            "number": 900,
            "issue_number": 315,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-stale-snapshot",
        }
        save_state(state_file, state)

    pr_decision_dir = tmp_path / "prs" / "pr-900"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "request_changes", "reviewed_head_sha": "sha-stale-snapshot"}),
        encoding="utf-8",
    )

    return _CompletedReworkScenario(
        sessions_dir=sessions_dir,
        state_file=state_file,
        gh=gh,
        config=config,
    )


def test_classify_dead_rework_session_completed_worktree_not_rolled_back(
    _completed_rework_scenario: _CompletedReworkScenario,
) -> None:
    from charlie_work.state import load_state
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    sessions_dir = _completed_rework_scenario.sessions_dir
    state_file = _completed_rework_scenario.state_file
    gh = _completed_rework_scenario.gh
    config = _completed_rework_scenario.config

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    state = load_state(state_file)
    entry = state["issues"]["315"]
    assert entry["status"] != "rework_requested"
    assert (315, config.labels.needs_rework) not in gh.labels_added
