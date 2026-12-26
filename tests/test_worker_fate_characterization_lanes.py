from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

import _git_templates
from _orphan_sweep_fixtures import _dead_worker_rework_bed, _run_orphan_sweep, _write_outcome
from _worktree_fixtures import _git, _init_bare_remote_and_clone

from charlie_work.config import (
    WORKER_OUTCOME_FILENAME,
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import resolved_layout
from charlie_work.process_utils import write_worker_terminal_status
from charlie_work.state import load_state
from charlie_work.worktree import worktree_path_for_branch
from _worker_fate_characterization_fixtures import (
    _no_pr_fake_gh,
    _seed_no_pr_dispatched_issue,
    _wg,
)
from _host_fixtures import host_probe


@pytest.fixture(scope="module", autouse=True)
def _warm_ebc_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        base = tmp_path_factory.mktemp("ebc-template-warmup")
        _init_bare_remote_and_clone(base)
        if _git_templates._REGISTRY.lookup("ebc") is None:
            return None
        return _git_templates.env_fingerprint()


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_ebc_git_template_warmed_by_module_setup(
    _warm_ebc_git_template: _git_templates.EnvKey | None, tmp_path: Path
) -> None:
    warmed_env = _warm_ebc_git_template
    assert warmed_env is not None, (
        "module setup did not leave the ebc template registered "
        "(warm-up missing or the build fell back to the fresh path)"
    )
    call_env = _git_templates.env_fingerprint()
    assert warmed_env == call_env, (
        "module warm-up ran under a different env fingerprint than the call "
        "phase; its template can never be looked up"
    )
    registry = _git_templates._REGISTRY
    keys_before = set(registry._templates)
    ebc_before = registry.materialized["ebc"]

    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        _init_bare_remote_and_clone(tmp_path)

    assert popen.call_count == 0, (
        "the call phase spawned a process instead of copying the template"
    )
    assert registry.materialized["ebc"] == ebc_before + 1
    assert set(registry._templates) == keys_before, (
        "the call phase built a new template instead of copying the warmed one"
    )


def _seed_dead_worker_fresh_outcome_and_clean_exit(
    tmp_path: Path, paths, sessions_dir: Path
) -> None:
    write_worker_terminal_status(
        sessions_dir / "issue-207.claude.terminal.json",
        pid=99999,
        exit_code=0,
        started_at="2026-01-01T00:00:00Z",
        ended_at="2026-01-01T00:05:00Z",
        duration_seconds=300.0,
    )
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": True, "pr_created": False, "head_sha": "abc123"},
        mtime=datetime.now(UTC),
    )


def test_flip4_request_changes_exit0_discards_fresh_outcome(tmp_path: Path, monkeypatch) -> None:
    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(
        tmp_path, decision="request_changes"
    )
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    _seed_dead_worker_fresh_outcome_and_clean_exit(tmp_path, paths, sessions_dir)

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "dispatched"
    events = state.get("events", [])
    assert any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_completed_outcome"
        and e["payload"].get("worker_outcome_head_sha") == "abc123"
        for e in events
    )
    assert any(
        e.get("kind") == "rework_outcome_skipped"
        and e["payload"].get("reason") == "remote_head_unavailable"
        for e in events
    )
    assert not any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_clean_exit_no_op"
        for e in events
    )
    assert not any(e.get("kind") == "orphaned_worker_recovered" for e in events)


def test_flip4_approved_rework_exit0_discards_fresh_outcome(tmp_path: Path, monkeypatch) -> None:
    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(
        tmp_path, decision="approved", pr_state_status="rework_requested"
    )
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    _seed_dead_worker_fresh_outcome_and_clean_exit(tmp_path, paths, sessions_dir)

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "dispatched"
    events = state.get("events", [])
    assert any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_completed_outcome"
        and e["payload"].get("worker_outcome_head_sha") == "abc123"
        for e in events
    )
    assert any(
        e.get("kind") == "rework_outcome_skipped"
        and e["payload"].get("reason") == "remote_head_unavailable"
        for e in events
    )
    assert not any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_clean_exit_no_op"
        for e in events
    )
    assert not any(e.get("kind") == "orphaned_worker_recovered" for e in events)


def test_flip4_nonzero_exit_still_consults_fresh_confirmed_push_outcome(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(
        tmp_path, decision="request_changes"
    )
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    write_worker_terminal_status(
        sessions_dir / "issue-207.claude.terminal.json",
        pid=99999,
        exit_code=1,
        started_at="2026-01-01T00:00:00Z",
        ended_at="2026-01-01T00:05:00Z",
        duration_seconds=300.0,
    )
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": True, "pr_created": False, "head_sha": "abc123"},
        mtime=datetime.now(UTC),
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "dispatched"
    events = state.get("events", [])
    assert any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_completed_outcome"
        and e["payload"].get("worker_outcome_head_sha") == "abc123"
        for e in events
    )
    assert not any(e.get("kind") == "orphaned_worker_recovered" for e in events)


def test_flip7_workflow_empty_terminal_outcome_falls_through_to_worktree(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    issue_number = 9107
    branch = "agent/issue-9107-test"
    state_file, sessions_dir = _seed_no_pr_dispatched_issue(tmp_path, config, issue_number, branch)

    fresh_ts = (datetime.now(UTC) + timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    write_worker_terminal_status(
        sessions_dir / f"issue-{issue_number}.claude.terminal.json",
        pid=99999,
        exit_code=1,
        started_at=fresh_ts,
        ended_at=fresh_ts,
        duration_seconds=300.0,
        worker_outcome={},
        worker_outcome_written_at=fresh_ts,
    )

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    (worktree_path / WORKER_OUTCOME_FILENAME).write_text(
        json.dumps(
            {
                "outcome": "blocked",
                "reason_kind": "cross_repo_scope",
                "detail": "targets a different repo",
            }
        ),
        encoding="utf-8",
    )

    fake_gh = _no_pr_fake_gh(tmp_path, config, issue_number)

    with (
        host_probe(monkeypatch, alive=False),
        patch("charlie_work.workflow.remote_branch_head_sha", return_value=None),
        patch("charlie_work.workflow.remote_branch_ahead_count", return_value=(0, None)),
    ):
        _detect_and_handle_orphaned_workers(
            sessions_dir, state_file, config, fake_gh, write_gate=_wg(state_file)
        )

    st = load_state(state_file)
    entry = st["issues"][str(issue_number)]
    assert entry["status"] == "escalated"
    assert entry.get("escalation_reason") == "worker_declared_blocked"


def test_flip7_read_rework_outcome_returns_empty_terminal_dict_unlike_workflow(
    tmp_path: Path,
) -> None:
    from charlie_work.rework_outcome import _read_rework_outcome

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    worktrees_dir = tmp_path / "worktrees"
    branch = "agent/issue-9108"
    write_worker_terminal_status(
        sessions_dir / "issue-9108.claude.terminal.json",
        pid=1,
        exit_code=1,
        started_at="2026-01-01T00:00:00Z",
        ended_at="2026-01-01T00:05:00Z",
        duration_seconds=1.0,
        worker_outcome={},
    )
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    (worktree_path / WORKER_OUTCOME_FILENAME).write_text(
        json.dumps({"push_succeeded": True, "pr_created": False, "head_sha": "realcontent"}),
        encoding="utf-8",
    )

    result = _read_rework_outcome(sessions_dir, tmp_path, worktrees_dir, 9108, branch)

    assert result == {"push_succeeded": True, "pr_created": False, "head_sha": "realcontent"}


def test_flip8_fresh_completed_outcome_ignores_pr_created_true(tmp_path: Path) -> None:
    from charlie_work.rework_outcome import fresh_completed_worker_outcome

    worktrees_dir = tmp_path / "worktrees"
    branch = "agent/issue-9109"
    dispatched_at = datetime.now(UTC) - timedelta(hours=1)
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome_path = worktree_path / WORKER_OUTCOME_FILENAME
    outcome_path.write_text(
        json.dumps({"push_succeeded": True, "pr_created": True, "head_sha": "abc999"}),
        encoding="utf-8",
    )
    fresh_ts = datetime.now(UTC).timestamp()
    os.utime(outcome_path, (fresh_ts, fresh_ts))

    result = fresh_completed_worker_outcome(
        worktree_path, issue_number=1, live_head_sha="abc999", dispatched_at=dispatched_at
    )

    assert result is not None
    assert result["pr_created"] is True


def _repo_with_pushed_and_local_commits(tmp_path: Path, branch: str) -> Path:
    _remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _git(repo_root, "checkout", "-b", branch)
    for i in range(2):
        (repo_root / f"pushed_{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        _git(repo_root, "add", f"pushed_{i}.txt")
        _git(repo_root, "commit", "-m", f"pushed commit {i}")
    _git(repo_root, "push", "-u", "origin", branch)
    (repo_root / "local_only.txt").write_text("local\n", encoding="utf-8")
    _git(repo_root, "add", "local_only.txt")
    _git(repo_root, "commit", "-m", "local-only commit, never pushed")
    return repo_root


def test_flip9_remote_branch_ahead_count_counts_only_pushed_commits(tmp_path: Path) -> None:
    from charlie_work.worktree import remote_branch_ahead_count

    branch = "agent/issue-9110"
    repo_root = _repo_with_pushed_and_local_commits(tmp_path, branch)

    ahead, error = remote_branch_ahead_count(repo_root, branch, "main")

    assert error is None
    assert ahead == 2


def test_flip9_local_worktree_ahead_count_counts_unpushed_commits_too(tmp_path: Path) -> None:
    from charlie_work.worktree import inspect_worktree_state

    branch = "agent/issue-9110"
    repo_root = _repo_with_pushed_and_local_commits(tmp_path, branch)

    inspection = inspect_worktree_state(repo_root, "main")

    assert inspection.ahead_count == 3


def test_preserve_rule6_throttle_exemption_reads_failure_kind_directly(tmp_path: Path) -> None:
    from _dws_facts import run_reap

    now = datetime.now(UTC)
    orphan_drift_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    entry: dict = {
        "dead_worker_failure_kind": "rate_limited",
        "orphan_drift_at": orphan_drift_at,
    }

    run = run_reap(
        entry,
        issue=9106,
        reap_minutes=60,
        max_rearms=3,
        throttled_until=(now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        now=now,
    )

    assert run.reaped is False
    assert run.commits == ()
    assert "throttle_reap_rearm_count" not in run.entry
    assert run.entry["orphan_drift_at"] == orphan_drift_at
    assert "throttle_reap_rearm_count" not in entry
    assert entry["orphan_drift_at"] == orphan_drift_at


def test_preserve_a2_is_worker_alive_and_is_session_alive_agree(tmp_path: Path) -> None:
    from charlie_work import worker_fate
    from charlie_work.worker import WorkerView

    def view(kind: str, pid: int | None) -> WorkerView:
        return WorkerView(
            adapter_kind=kind,
            issue_number=1,
            repo_key="",
            pid=pid,
            started_at="2026-01-01T00:00:00Z",
            process_start_time=None,
            log_path=str(tmp_path / "log.txt"),
            worktree_path=str(tmp_path),
            error=None,
            failure_kind=None,
            reclaimed=None,
        )

    dead_pid = 999_999_937
    for pid in (None, 0, -1, dead_pid):
        expected = worker_fate.is_alive(pid, None)
        for kind in ("devin", "claude-code", "api", "opencode"):
            assert view(kind, pid).is_alive() is expected, (kind, pid)
    assert worker_fate.is_alive(None, None) is False
    assert worker_fate.is_alive(0, None) is False
    assert worker_fate.is_alive(-1, None) is False
    assert view("no-such-adapter", os.getpid()).is_alive() is False
    for kind in ("devin", "claude-code", "api", "opencode"):
        assert view(kind, os.getpid()).is_alive() is True, kind
