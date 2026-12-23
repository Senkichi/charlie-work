from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.supervise import has_delta, take_snapshot


def test_has_delta_no_change_returns_false(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    snap1 = take_snapshot(sessions, prs)
    snap2 = take_snapshot(sessions, prs)
    assert has_delta(snap1, snap2) is False


def test_has_delta_live_count_change_returns_true(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    snap1 = take_snapshot(sessions, prs)
    (sessions / "issue-1.json").write_text("{}", encoding="utf-8")
    snap2 = take_snapshot(sessions, prs)
    assert has_delta(snap1, snap2) is True


def test_has_delta_sidecar_mtime_change_returns_true(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    sidecar = sessions / "issue-1.json"
    sidecar.write_text("{}", encoding="utf-8")
    snap1 = take_snapshot(sessions, prs)
    import os

    os.utime(sidecar, (sidecar.stat().st_atime + 1, sidecar.stat().st_mtime + 1))
    snap2 = take_snapshot(sessions, prs)
    assert has_delta(snap1, snap2) is True


def test_take_snapshot_verdict_mtimes_keys_on_pr_parent_not_filename(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    pr1_dir = prs / "pr-1"
    pr1_dir.mkdir()
    pr2_dir = prs / "pr-2"
    pr2_dir.mkdir()
    verdict1 = pr1_dir / "review-decision.json"
    verdict2 = pr2_dir / "review-decision.json"
    verdict1.write_text('{"decision": "approved"}', encoding="utf-8")
    verdict2.write_text('{"decision": "approved"}', encoding="utf-8")

    import os

    shared_mtime = 1_700_000_000.0
    os.utime(verdict1, (shared_mtime, shared_mtime))
    os.utime(verdict2, (shared_mtime, shared_mtime))

    snap1 = take_snapshot(sessions, prs)
    assert len(snap1.verdict_mtimes) == 2, (
        "two PRs with identical verdict mtimes collapsed into one entry -- "
        "verdict_mtimes is keyed on path.name instead of the PR parent dir"
    )

    os.utime(verdict1, (shared_mtime + 5, shared_mtime + 5))
    snap2 = take_snapshot(sessions, prs)
    assert has_delta(snap1, snap2) is True


def test_has_delta_new_verdict_file_returns_true(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    snap1 = take_snapshot(sessions, prs)
    pr_dir = prs / "pr-1"
    pr_dir.mkdir()
    (pr_dir / "review-decision.json").write_text('{"decision": "approved"}', encoding="utf-8")
    snap2 = take_snapshot(sessions, prs)
    assert has_delta(snap1, snap2) is True


def test_take_snapshot_excludes_launch_failure_sidecar(tmp_path: Path) -> None:
    import json
    from charlie_work.devin_shell import SessionRecord

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()

    sidecar = sessions / "issue-1.json"
    sidecar.write_text(
        json.dumps(
            SessionRecord(
                issue_number=1,
                branch="agent/issue-1-x",
                worktree_path="/tmp/worktree",
                prompt_path="/tmp/prompt.md",
                command=("devin",),
                pid=None,
                started_at="2024-01-01T00:00:00Z",
                log_path="/tmp/issue-1.log",
                error="worktree path already exists",
            ).to_dict()
        ),
        encoding="utf-8",
    )

    snap = take_snapshot(sessions, prs)
    assert snap.live_count == 0
    assert len(snap.sidecar_mtimes) == 1


def test_take_snapshot_outcome_mtimes_default_empty_without_worktrees_dir(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    snap = take_snapshot(sessions, prs)
    assert snap.outcome_mtimes == frozenset()


def test_has_delta_new_outcome_file_returns_true(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()

    snap1 = take_snapshot(sessions, prs, worktrees)
    assert snap1.outcome_mtimes == frozenset()

    wt_dir = worktrees / "agent-issue-1-x"
    wt_dir.mkdir()
    (wt_dir / ".worker-outcome.json").write_text(
        '{"push_succeeded": true, "pr_created": false}', encoding="utf-8"
    )
    snap2 = take_snapshot(sessions, prs, worktrees)
    assert len(snap2.outcome_mtimes) == 1
    assert has_delta(snap1, snap2) is True


def test_take_snapshot_outcome_mtimes_keys_on_worktree_parent_not_filename(
    tmp_path: Path,
) -> None:
    import os

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()

    wt1 = worktrees / "agent-issue-1-x"
    wt1.mkdir()
    wt2 = worktrees / "agent-issue-2-y"
    wt2.mkdir()
    outcome1 = wt1 / ".worker-outcome.json"
    outcome2 = wt2 / ".worker-outcome.json"
    outcome1.write_text('{"push_succeeded": true, "pr_created": false}', encoding="utf-8")
    outcome2.write_text('{"push_succeeded": true, "pr_created": false}', encoding="utf-8")

    shared_mtime = 1_700_000_000.0
    os.utime(outcome1, (shared_mtime, shared_mtime))
    os.utime(outcome2, (shared_mtime, shared_mtime))

    snap = take_snapshot(sessions, prs, worktrees)
    assert len(snap.outcome_mtimes) == 2


def test_take_snapshot_counts_alive_workers_not_sidecar_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import json
    from charlie_work.devin_shell import SessionRecord

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    prs = tmp_path / "prs"
    prs.mkdir()

    sidecar = sessions / "issue-1.json"
    sidecar.write_text(
        json.dumps(
            SessionRecord(
                issue_number=1,
                branch="agent/issue-1-x",
                worktree_path="/tmp/worktree",
                prompt_path="/tmp/prompt.md",
                command=("devin",),
                pid=12345,
                started_at="2024-01-01T00:00:00Z",
                log_path="/tmp/issue-1.log",
            ).to_dict()
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    snap = take_snapshot(sessions, prs)
    assert snap.live_count == 1
