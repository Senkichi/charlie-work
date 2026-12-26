from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from _fakes_github import FakeGitHub
from _helpers import _init_git_repo
from charlie_work.config import OrchestratorConfig
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.workflow import (
    _detect_and_handle_stalled_reviews,
    _reap_orphaned_review_checkouts,
)
from charlie_work.write_gate import WriteGate


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def test_reap_completed_review_checkouts_removes_checkout_once_reviewer_exited(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    from charlie_work.workflow import _reap_completed_review_checkouts
    from charlie_work.worktree import create_review_checkout

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    reviews_dir = tmp_path / "reviews"

    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    checkout = create_review_checkout(repo_root, 200, head_sha, reviews_dir=reviews_dir)
    assert checkout.path.exists()

    reviews_dir.mkdir(parents=True, exist_ok=True)
    sidecar = {
        "issue_number": 200,
        "branch": "agent/issue-20-fix",
        "worktree_path": str(checkout.path),
        "prompt_path": str(checkout.path / ".orchestrator-prompt.md"),
        "command": ["claude", "-p"],
        "pid": 999999999,
        "started_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "log_path": str(reviews_dir / "issue-200.claude.log"),
        "error": None,
        "process_start_time": 1.0,
    }
    (reviews_dir / "issue-200.claude.json").write_text(json.dumps(sidecar), encoding="utf-8")

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {},
                "prs": {
                    "200": {
                        "number": 200,
                        "review_dispatch_status": "review_dispatch_completed",
                        "reviewer_pid": None,
                        "reviewer_process_start_time": None,
                    }
                },
                "events": [],
            }
        ),
        encoding="utf-8",
    )

    reaped = _reap_completed_review_checkouts(repo_root, reviews_dir, state_file)

    assert reaped == [200]
    assert not checkout.path.exists()


def test_reap_completed_review_checkouts_skips_while_reviewer_still_alive(
    tmp_path: Path,
) -> None:
    from charlie_work.claude_code import _get_process_start_time
    from charlie_work.workflow import _reap_completed_review_checkouts
    from charlie_work.worktree import create_review_checkout

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    reviews_dir = tmp_path / "reviews"

    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    checkout = create_review_checkout(repo_root, 201, head_sha, reviews_dir=reviews_dir)

    reviews_dir.mkdir(parents=True, exist_ok=True)
    current_pid = os.getpid()
    sidecar = {
        "issue_number": 201,
        "branch": "agent/issue-21-fix",
        "worktree_path": str(checkout.path),
        "prompt_path": str(checkout.path / ".orchestrator-prompt.md"),
        "command": ["claude", "-p"],
        "pid": current_pid,
        "started_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "log_path": str(reviews_dir / "issue-201.claude.log"),
        "error": None,
        "process_start_time": _get_process_start_time(current_pid),
    }
    (reviews_dir / "issue-201.claude.json").write_text(json.dumps(sidecar), encoding="utf-8")

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {},
                "prs": {
                    "201": {
                        "number": 201,
                        "review_dispatch_status": "review_dispatch_completed",
                        "reviewer_pid": None,
                        "reviewer_process_start_time": None,
                    }
                },
                "events": [],
            }
        ),
        encoding="utf-8",
    )

    reaped = _reap_completed_review_checkouts(repo_root, reviews_dir, state_file)

    assert reaped == []
    assert checkout.path.exists()


def test_reap_orphaned_review_checkouts_clears_merged_pr_dispatch_state(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.state import empty_state
    from charlie_work.workflow import _reap_orphaned_review_checkouts

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state_file = tmp_path / "state.json"

    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
        "reviewer_pid": 12345,
        "reviewer_process_start_time": 1.0,
    }
    save_state(state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 100,
            "title": "Fix #1",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-1-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "body": "Closes #1",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]

    removed_calls: list[tuple[Path, int, Path | None]] = []

    def fake_remove_review_checkout(
        repo_root_arg: Path, pr_number: int, *, reviews_dir: Path | None = None
    ) -> bool:
        removed_calls.append((repo_root_arg, pr_number, reviews_dir))
        return True

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", fake_remove_review_checkout
    )

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert reaped == [100]
    assert len(removed_calls) == 1
    assert removed_calls[0][0] == repo_root
    assert removed_calls[0][1] == 100
    assert removed_calls[0][2] == reviews_dir

    new_state = load_state(state_file)
    assert new_state["prs"]["100"]["review_dispatch_status"] is None
    assert new_state["prs"]["100"]["review_dispatched_at"] is None
    assert new_state["prs"]["100"]["reviewer_pid"] is None
    assert new_state["prs"]["100"]["reviewer_process_start_time"] is None
    assert new_state["prs"]["100"]["status"] == "merged"


def test_reap_orphaned_review_checkouts_defers_while_reviewer_alive(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.state import empty_state, load_state, save_state
    from charlie_work.workflow import _reap_orphaned_review_checkouts

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state_file = tmp_path / "state.json"

    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
        "reviewer_pid": 12345,
        "reviewer_process_start_time": 1.0,
    }
    save_state(state_file, state)

    sidecar = {
        "issue_number": 100,
        "branch": "agent/issue-100-fix",
        "worktree_path": str(reviews_dir / "pr-100"),
        "prompt_path": str(reviews_dir / "pr-100" / ".orchestrator-prompt.md"),
        "command": ["claude", "-p"],
        "pid": 12345,
        "started_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "log_path": str(reviews_dir / "issue-100.claude.log"),
        "error": None,
        "process_start_time": 1.0,
        "adapter_kind": "claude-code",
    }
    (reviews_dir / "issue-100.claude.json").write_text(json.dumps(sidecar), encoding="utf-8")

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 100,
            "title": "Fix #1",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-100-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "body": "Closes #1",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]

    removed_calls: list[tuple[Path, int, Path | None]] = []

    def fake_remove_review_checkout(
        repo_root_arg: Path, pr_number: int, *, reviews_dir: Path | None = None
    ) -> bool:
        removed_calls.append((repo_root_arg, pr_number, reviews_dir))
        return True

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", fake_remove_review_checkout
    )

    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: True)
    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert reaped == []
    assert removed_calls == []
    new_state = load_state(state_file)
    assert new_state["prs"]["100"]["review_dispatch_status"] == "review_dispatch_dispatched"

    removed_calls.clear()
    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: False)
    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert reaped == [100]
    assert len(removed_calls) == 1
    assert removed_calls[0][1] == 100
    new_state = load_state(state_file)
    assert new_state["prs"]["100"]["review_dispatch_status"] is None
    assert new_state["prs"]["100"]["status"] == "merged"


def test_reap_orphaned_review_checkouts_reaps_sidecar_stops_stalled_ping_pong(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.state import empty_state
    from charlie_work.workflow import _reap_orphaned_review_checkouts

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state_file = tmp_path / "state.json"

    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
        "reviewer_pid": 12345,
        "reviewer_process_start_time": 1.0,
    }
    save_state(state_file, state)

    sidecar = {
        "issue_number": 100,
        "branch": "agent/issue-100-fix",
        "worktree_path": str(reviews_dir / "pr-100"),
        "prompt_path": str(reviews_dir / "pr-100" / ".orchestrator-prompt.md"),
        "command": ["claude", "-p"],
        "pid": 999999999,
        "started_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "log_path": str(reviews_dir / "issue-100.claude.log"),
        "error": None,
        "process_start_time": 1.0,
        "adapter_kind": "claude-code",
    }
    sidecar_path = reviews_dir / "issue-100.claude.json"
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 100,
            "title": "Fix #1",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-100-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "body": "Closes #1",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", lambda *a, **k: True
    )
    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: False)

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert reaped == [100]
    assert not sidecar_path.exists()

    stalled = _detect_and_handle_stalled_reviews(
        reviews_dir, state_file, config, repo_root, write_gate=_wg(state_file)
    )

    assert stalled == []
    state_after = load_state(state_file)
    assert not any(
        e.get("kind") == "review_dispatch_stalled" for e in state_after.get("events", [])
    )


def test_reap_orphaned_review_checkouts_warns_once_and_retries_on_checkout_failure(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.state import empty_state
    from charlie_work.workflow import _reap_orphaned_review_checkouts

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    checkout_dir = reviews_dir / "pr-100"
    checkout_dir.mkdir()
    state_file = tmp_path / "state.json"

    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
        "reviewer_pid": 12345,
        "review_process_start_time": 1.0,
    }
    save_state(state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 100,
            "title": "Fix #1",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-100-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "body": "Closes #1",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]

    call_count = 0

    def fake_remove_review_checkout(
        repo_root_arg: Path, pr_number: int, *, reviews_dir: Path | None = None
    ) -> bool:
        nonlocal call_count
        call_count += 1
        return False

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", fake_remove_review_checkout
    )
    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: False)

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert reaped == []
    assert call_count == 1
    state_after = load_state(state_file)
    assert state_after["prs"]["100"]["status"] == "merged"
    assert state_after["prs"]["100"]["review_dispatch_status"] is None
    assert state_after["prs"]["100"]["review_checkout_removal_warned"] is True
    assert not any(
        e.get("kind") == "review_dispatch_lifecycle_reaped" for e in state_after.get("events", [])
    )
    warning_events = [
        e
        for e in state_after.get("events", [])
        if e.get("kind") == "review_checkout_removal_failed"
    ]
    assert len(warning_events) == 1

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert reaped == []
    assert call_count == 2
    state_after = load_state(state_file)
    warning_events = [
        e
        for e in state_after.get("events", [])
        if e.get("kind") == "review_checkout_removal_failed"
    ]
    assert len(warning_events) == 1

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", lambda *a, **k: True
    )
    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert reaped == [100]
    assert call_count == 2
    state_after = load_state(state_file)
    assert state_after["prs"]["100"].get("review_checkout_removal_warned") is None
    assert any(
        e.get("kind") == "review_dispatch_lifecycle_reaped" for e in state_after.get("events", [])
    )


def test_reap_orphaned_review_checkouts_overwrites_stale_reviewing_status(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.state import empty_state
    from charlie_work.workflow import _reap_orphaned_review_checkouts

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    state_file = tmp_path / "state.json"

    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["200"] = {
        "number": 200,
        "issue_number": 199,
        "status": "reviewing",
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-01T00:00:00Z",
        "reviewer_pid": 99999,
        "reviewer_process_start_time": 1.0,
        "prompt_path": str(tmp_path / "prompt.md"),
        "decision_path": str(tmp_path / "decision.json"),
    }
    save_state(state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 200,
            "title": "Fix #199",
            "url": "https://example.test/pull/200",
            "headRefName": "agent/issue-199-fix",
            "baseRefName": "main",
            "headRefOid": "sha-200",
            "body": "Closes #199",
            "labels": [],
            "isCrossRepository": False,
            "state": "CLOSED",
        }
    ]

    monkeypatch.setattr(
        "charlie_work.stalled_review_reap.remove_review_checkout", lambda *a, **k: True
    )
    monkeypatch.setattr("charlie_work.worker.WorkerView.is_alive", lambda self: False)

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )
    assert reaped == [200]
    state_after = load_state(state_file)
    assert state_after["prs"]["200"]["status"] == "closed"
    assert state_after["prs"]["200"]["review_dispatch_status"] is None


def test_reap_orphaned_review_checkouts_aggregates_same_pass_events(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    state_file = tmp_path / "state.json"
    config = OrchestratorConfig()

    prs = [100, 200, 300]
    state = empty_state()
    for pr in prs:
        state["prs"][str(pr)] = {
            "number": pr,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": "2026-07-20T00:00:00Z",
            "reviewer_pid": 12345,
            "reviewer_process_start_time": 1.0,
        }
    save_state(state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": pr,
            "title": f"Fix #{pr}",
            "url": f"https://example.test/pull/{pr}",
            "headRefName": f"agent/issue-{pr}-fix",
            "baseRefName": "main",
            "headRefOid": f"sha-{pr}",
            "body": f"Closes #{pr}",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
        for pr in prs
    ]

    reaped = _reap_orphaned_review_checkouts(
        fake_gh, repo_root, reviews_dir, state_file, config, write_gate=_wg(state_file)
    )

    assert reaped == prs
    state_after = load_state(state_file)
    sweep = [
        e
        for e in state_after["events"]
        if e.get("kind") == "review_dispatch_lifecycle_reaped_sweep"
    ]
    assert len(sweep) == 1
    assert sweep[0]["payload"]["count"] == len(prs)
    assert set(sweep[0]["payload"]["pr_numbers"]) == set(prs)
