from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _dead_session_fixtures import _write_flat_review_decision
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from charlie_work.config import (
    WORKER_OUTCOME_FILENAME,
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)
from charlie_work.worktree import worktree_path_for_branch


def _janitor_green_orphan_pr(issue_number: int, pr_number: int, head_sha: str) -> dict[str, Any]:
    return {
        "number": pr_number,
        "title": f"Fix #{issue_number}: thing",
        "url": f"https://example.test/pull/{pr_number}",
        "headRefName": f"agent/issue-{issue_number}",
        "baseRefName": "main",
        "headRefOid": head_sha,
        "mergeStateStatus": "CLEAN",
        "body": f"Closes #{issue_number}\n\nBody.",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }


def _dead_worker_rework_bed(
    tmp_path: Path,
    *,
    decision: str = "request_changes",
    pr_state_status: str | None = None,
    config: OrchestratorConfig | None = None,
    janitor_green: bool = False,
    flat_decision_extra: dict[str, Any] | None = None,
) -> tuple[Any, Any, Any, str]:
    if config is None:
        config = OrchestratorConfig(
            devin=DevinConfig(),
            worker=WorkerRoleConfig(harness="devin-shell"),
            watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    dispatched_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": dispatched_at,
        "branch_name": "agent/issue-207",
    }
    state["prs"]["100"] = {
        "decision": decision,
        "reviewed_head_sha": "abc123",
    }
    if pr_state_status is not None:
        state["prs"]["100"]["status"] = pr_state_status
    save_state(paths.state_file, state)
    if flat_decision_extra is None:
        _write_flat_review_decision(paths, 100, decision, "abc123")
    else:
        pr_dir = paths.prs / "pr-100"
        pr_dir.mkdir(parents=True, exist_ok=True)
        (pr_dir / "review-decision.json").write_text(
            json.dumps(
                {
                    "decision": decision,
                    "reviewed_head_sha": "abc123",
                    **flat_decision_extra,
                }
            ),
            encoding="utf-8",
        )

    pr: dict[str, Any] = (
        _janitor_green_orphan_pr(207, 100, "abc123")
        if janitor_green
        else {
            "number": 100,
            "headRefOid": "abc123",
            "isCrossRepository": False,
            "headRepository": {"owner": {"login": "test"}, "name": "repo"},
            "headRefName": "agent/issue-207",
        }
    )

    fake_gh = FakeGitHub(repo_root=tmp_path)
    fake_gh.prs = [pr]
    fake_gh.issues.append(
        {
            "number": 207,
            "title": "Test issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    )
    return config, paths, fake_gh, dispatched_at


def _write_outcome(
    paths: Any, tmp_path: Path, payload: dict[str, Any], *, mtime: datetime | None = None
) -> Path:
    worktree_path = worktree_path_for_branch(tmp_path, "agent/issue-207", paths.worktrees)
    worktree_path.mkdir(parents=True, exist_ok=True)
    outcome_path = worktree_path / WORKER_OUTCOME_FILENAME
    outcome_path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        ts = mtime.timestamp()
        os.utime(outcome_path, (ts, ts))
    return outcome_path


def _run_orphan_sweep(
    tmp_path: Path,
    paths: Any,
    config: Any,
    fake_gh: Any,
    monkeypatch,
    *,
    review_callback: Any = None,
    dry_run: bool = False,
) -> None:
    from _host_fixtures import host_probe

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            review_callback=review_callback,
            write_gate=_wg(paths.state_file, dry_run=dry_run),
        )
