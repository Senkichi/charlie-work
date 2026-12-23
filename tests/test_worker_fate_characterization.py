from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from _orphan_sweep_fixtures import _dead_worker_rework_bed, _run_orphan_sweep, _write_outcome
from _salvage_fixtures import _SalvageTestGitHub, _salvage_labels
from _worktree_fixtures import _git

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


def test_flip1_a9_workflow_uses_stale_worker_outcome_from_prior_dispatch(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20, max_auto_redispatch=3),
    )
    issue_number = 9101
    branch = "agent/issue-9101-test"
    state_file, sessions_dir = _seed_no_pr_dispatched_issue(tmp_path, config, issue_number, branch)

    worktrees_dir = resolved_layout(config, tmp_path).worktrees
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome_path = worktree_path / WORKER_OUTCOME_FILENAME
    outcome_path.write_text(
        json.dumps({"push_succeeded": True, "pr_created": False, "head_sha": "leftover999"}),
        encoding="utf-8",
    )
    stale_ts = (datetime.now(UTC) - timedelta(hours=2)).timestamp()
    os.utime(outcome_path, (stale_ts, stale_ts))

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
    assert entry["status"] == "dispatched"
    assert entry.get("pr_number") is None
    events = st.get("events", [])
    assert not any(e.get("kind") == "worker_handoff_pr_opened" for e in events)


def test_flip1_a5_live_handoff_finalize_ignores_dispatched_at(tmp_path: Path) -> None:
    from charlie_work.dead_worker_sweep.live_handoff import collect_stale_live_handoff_pids

    now = datetime.now(UTC)
    branch = "agent/issue-9102"
    worktrees_dir = tmp_path / "worktrees"
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome_path = worktree_path / WORKER_OUTCOME_FILENAME
    outcome_path.write_text(
        json.dumps({"push_succeeded": True, "pr_created": False, "head_sha": "deadbeef"}),
        encoding="utf-8",
    )
    stale_ts = (now - timedelta(hours=2)).timestamp()
    os.utime(outcome_path, (stale_ts, stale_ts))

    live_pid_entries = {
        9102: {
            "branch_name": branch,
            "worker_pid": 4343,
            "dispatched_at": (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        }
    }

    candidates = collect_stale_live_handoff_pids(
        live_pid_entries,
        worker_outcome_finalize_minutes=15,
        repo_root=tmp_path,
        worktrees_dir=worktrees_dir,
        now=now,
        sessions_dir=tmp_path / "sessions",
    )

    assert candidates == {}


def test_flip5_live_handoff_finalize_withholds_fresh_outcome_until_threshold(
    tmp_path: Path,
) -> None:
    from charlie_work.dead_worker_sweep.live_handoff import collect_stale_live_handoff_pids

    now = datetime.now(UTC)
    branch = "agent/issue-9105"
    worktrees_dir = tmp_path / "worktrees"
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome_path = worktree_path / WORKER_OUTCOME_FILENAME
    outcome_path.write_text(
        json.dumps({"push_succeeded": True, "pr_created": False, "head_sha": "cafefeed"}),
        encoding="utf-8",
    )
    fresh_ts = (now - timedelta(minutes=2)).timestamp()
    os.utime(outcome_path, (fresh_ts, fresh_ts))

    live_pid_entries = {9105: {"branch_name": branch, "worker_pid": 4242}}

    candidates = collect_stale_live_handoff_pids(
        live_pid_entries,
        worker_outcome_finalize_minutes=15,
        repo_root=tmp_path,
        worktrees_dir=worktrees_dir,
        now=now,
        sessions_dir=tmp_path / "sessions",
    )

    assert 9105 in candidates
    assert candidates[9105]["worker_outcome"]["head_sha"] == "cafefeed"


def test_b9_live_handoff_finalize_omitted_pr_created_is_not_a_confirmed_no_pr(
    tmp_path: Path,
) -> None:
    from charlie_work.dead_worker_sweep.live_handoff import collect_stale_live_handoff_pids

    now = datetime.now(UTC)
    branch = "agent/issue-9106"
    worktrees_dir = tmp_path / "worktrees"
    worktree_path = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome_path = worktree_path / WORKER_OUTCOME_FILENAME
    outcome_path.write_text(
        json.dumps({"push_succeeded": True, "head_sha": "b01dface"}),
        encoding="utf-8",
    )
    fresh_ts = (now - timedelta(minutes=2)).timestamp()
    os.utime(outcome_path, (fresh_ts, fresh_ts))

    live_pid_entries = {9106: {"branch_name": branch, "worker_pid": 4242}}

    candidates = collect_stale_live_handoff_pids(
        live_pid_entries,
        worker_outcome_finalize_minutes=15,
        repo_root=tmp_path,
        worktrees_dir=worktrees_dir,
        now=now,
        sessions_dir=tmp_path / "sessions",
    )

    assert candidates == {}, "an omitted pr_created must not be treated as a confirmed no-PR push"


def test_flip2_with_pr_fresh_blocked_outcome_falls_through_to_redispatch(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(
        tmp_path, decision="request_changes"
    )
    _write_outcome(
        paths,
        tmp_path,
        {
            "outcome": "blocked",
            "reason_kind": "ambiguous_scope",
            "detail": "needs a human to disambiguate",
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
        },
        mtime=datetime.now(UTC),
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_declared_blocked"
    assert (207, config.labels.operator_queue) in fake_gh.labels_added
    assert (207, config.labels.in_progress) in fake_gh.labels_removed
    events = state.get("events", [])
    assert any(
        e.get("kind") == "worker_declared_blocked"
        and e["payload"].get("reason_kind") == "ambiguous_scope"
        for e in events
    )
    assert not any(
        e.get("kind") == "orphaned_worker_recovered"
        and e["payload"].get("reason") == "dead_worker_with_request_changes"
        for e in events
    )


def test_flip2_with_pr_fresh_blocked_outcome_and_clean_exit_still_escalates(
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
        exit_code=0,
        started_at="2026-01-01T00:00:00Z",
        ended_at="2026-01-01T00:05:00Z",
        duration_seconds=300.0,
    )
    _write_outcome(
        paths,
        tmp_path,
        {
            "outcome": "blocked",
            "reason_kind": "ambiguous_scope",
            "detail": "needs a human to disambiguate",
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
        },
        mtime=datetime.now(UTC),
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_declared_blocked"
    assert (207, config.labels.operator_queue) in fake_gh.labels_added
    assert (207, config.labels.in_progress) in fake_gh.labels_removed
    events = state.get("events", [])
    assert any(
        e.get("kind") == "worker_declared_blocked"
        and e["payload"].get("reason_kind") == "ambiguous_scope"
        for e in events
    )
    assert not any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_clean_exit_no_op"
        for e in events
    )
    assert not any(e.get("kind") == "orphaned_worker_recovered" for e in events)


def test_flip2_approved_rework_fresh_blocked_outcome_and_clean_exit_still_escalates(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, fake_gh, dispatched_at = _dead_worker_rework_bed(
        tmp_path, decision="approved", pr_state_status="rework_requested"
    )
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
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
        {
            "outcome": "blocked",
            "reason_kind": "ambiguous_scope",
            "detail": "needs a human to disambiguate",
            "push_succeeded": True,
            "pr_created": False,
            "head_sha": "abc123",
        },
        mtime=datetime.now(UTC),
    )

    _run_orphan_sweep(tmp_path, paths, config, fake_gh, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_declared_blocked"
    assert (207, config.labels.operator_queue) in fake_gh.labels_added
    assert (207, config.labels.in_progress) in fake_gh.labels_removed
    events = state.get("events", [])
    assert any(
        e.get("kind") == "worker_declared_blocked"
        and e["payload"].get("reason_kind") == "ambiguous_scope"
        for e in events
    )
    assert not any(
        e.get("kind") == "orphaned_worker_drift"
        and e["payload"].get("reason") == "dead_worker_clean_exit_no_op"
        for e in events
    )
    assert not any(e.get("kind") == "orphaned_worker_recovered" for e in events)


def test_flip3_dead_worker_reap_salvage_pushes_local_only_commits(
    tmp_path: Path, monkeypatch
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=tmp_path)
    monkeypatch.setattr(
        "charlie_work.dead_worker_sweep.effects_pr.push_branch", lambda *a, **k: (True, None)
    )

    from charlie_work.workflow import _attempt_salvage

    salvaged, error = _attempt_salvage(
        gh=gh,
        config=config,
        repo_root=tmp_path,
        worktree_path=tmp_path,
        branch="agent/issue-9103",
        base_ref="main",
        issue_number=9103,
        active_labels=active_labels,
        issue_labels=issue_labels,
        state_file=state_file,
        failure_kind="unpublished_work",
        issue_title="Local-only commits, never pushed",
        write_gate=_wg(state_file),
    )

    assert salvaged is True
    assert error is None
    assert len(gh.prs_created) == 1
    state = load_state(state_file)
    events = [e for e in state["events"] if e["kind"] == "session_salvaged"]
    assert len(events) == 1
    assert events[0]["payload"]["issue_number"] == 9103


def test_flip3_worktree_refuse_to_reset_treats_local_commits_as_unsafe(tmp_path: Path) -> None:
    from _unescalate_fixtures import _stranded_state, _stranded_worktree_bed

    from charlie_work.worktree import (
        WORKTREE_UNSAFE_KIND_LOCAL_COMMITS,
        _worktree_refuse_to_reset_reason,
        _worktree_unsafe_kind_from_reason,
    )

    branch = "agent/issue-9103"
    app, repo_root, wt_path, remote = _stranded_worktree_bed(tmp_path, branch)

    reason = _worktree_refuse_to_reset_reason(repo_root, branch, "", wt_path)
    assert reason is not None
    assert "local commit" in reason
    assert _worktree_unsafe_kind_from_reason(reason) == WORKTREE_UNSAFE_KIND_LOCAL_COMMITS

    assert app._worktree_still_unsafe(123, _stranded_state(branch)) is None

    assert (
        _git(remote, "rev-parse", f"refs/heads/{branch}").stdout.strip()
        == _git(wt_path, "rev-parse", "HEAD").stdout.strip()
    )
    assert _worktree_refuse_to_reset_reason(repo_root, branch, "", wt_path) is None
