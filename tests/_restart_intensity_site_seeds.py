"""Seed builders for the Restart-intensity cap characterization rows.

The helpers here build the small, wall-clock-recent issue histories the cap
comparisons read, plus the two app rigs (Rework and fresh dispatch) and the
dead ``WorkerView`` restore input. They are test seeds only: production entry
points and assertions stay in ``tests/test_restart_intensity_sites.py``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _dead_session_fixtures import _write_flat_review_decision
from _fakes_github import FakeGitHub
from charlie_work.adapters import SessionDispatchResult
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.dead_worker_sweep.effects_rework import _reap_restore_rework_requested
from charlie_work.host.fakes import FakeProcessProbe, FakeWorkerLauncher
from charlie_work.paths import RuntimePaths, runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.worker import WorkerView
from charlie_work.worker_launch_outcome import LaunchFailureOutcome, record_failed_launch
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate

ISSUE = 123
PR = 456
HEAD = "sha-abc123"
BRANCH = "agent/issue-123-fix-search"
DEAD_PID = 99999
WINDOW_MINUTES = 240


@dataclass(frozen=True)
class ReworkRig:
    app: OrchestratorApp
    paths: RuntimePaths
    config: OrchestratorConfig
    gh: FakeGitHub


@dataclass(frozen=True)
class FreshRig:
    app: OrchestratorApp
    paths: RuntimePaths
    config: OrchestratorConfig
    gh: FakeGitHub


def recent_stamps(count: int) -> list[str]:
    """``count`` distinct wall-clock stamps, a few minutes old and inside 240 minutes."""
    now = datetime.now(UTC)
    return [
        (now - timedelta(minutes=5 + index)).isoformat().replace("+00:00", "Z")
        for index in range(count)
    ]


def cap_config(*, cap: int = 3) -> OrchestratorConfig:
    return OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(
            max_auto_redispatch=cap,
            redispatch_window_minutes=WINDOW_MINUTES,
        ),
    )


def install_successful_worker_launch(fake_host: Any, *, pid: int = DEAD_PID) -> FakeWorkerLauncher:
    """Install a launcher that reports success with a fingerprinted, dead pid."""

    def launched(_repo_root, _manifest, _results, settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter=settings.adapter,
                ok=True,
                pid=pid,
                process_start_time=1.0,
            )
            for request in requests
        ]

    launcher = FakeWorkerLauncher([launched])
    fake_host(worker_launch=launcher, probe=FakeProcessProbe({}))
    return launcher


def seed_rework_state(
    paths: RuntimePaths,
    *,
    status: str = "rework_requested",
    redispatch: int = 0,
    deaths: int = 0,
    blocked: int = 0,
    reviewed_head: bool,
    branch: bool = False,
) -> None:
    """Seed issue 123 and, when requested, the unchanged reviewed head of PR 456."""
    paths.root.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "number": ISSUE,
        "title": "Fix search",
        "url": "https://example.test/issues/123",
        "status": status,
    }
    if redispatch:
        entry["redispatch_at"] = recent_stamps(redispatch)
    if deaths:
        entry["worker_death_at"] = recent_stamps(deaths)
    if blocked:
        entry["blocked_environment_at"] = recent_stamps(blocked)
    if branch:
        entry["branch_name"] = BRANCH
    if status == "dispatched":
        entry["dispatched_at"] = recent_stamps(1)[0]
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(ISSUE)] = entry
        if reviewed_head:
            state["prs"][str(PR)] = {
                "number": PR,
                "issue_number": ISSUE,
                "decision": "request_changes",
                "reviewed_head_sha": HEAD,
            }
        save_state(paths.state_file, state)


def write_rework_prompt(paths: RuntimePaths) -> None:
    pr_dir = paths.prs / f"pr-{PR}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")


def write_request_changes_decision(paths: RuntimePaths) -> None:
    _write_flat_review_decision(paths, PR, "request_changes", HEAD)


def make_rework_rig(
    tmp_path: Path,
    *,
    cap: int = 3,
    dry_run: bool = False,
    status: str = "rework_requested",
    redispatch: int = 0,
    deaths: int = 0,
    blocked: int = 0,
    reviewed_head: bool,
    branch: bool = False,
) -> ReworkRig:
    config = cap_config(cap=cap)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    seed_rework_state(
        paths,
        status=status,
        redispatch=redispatch,
        deaths=deaths,
        blocked=blocked,
        reviewed_head=reviewed_head,
        branch=branch,
    )
    write_rework_prompt(paths)
    gh = FakeGitHub(repo_root=tmp_path)
    gh.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)
    return ReworkRig(app=app, paths=paths, config=config, gh=gh)


def make_fresh_rig(
    tmp_path: Path,
    *,
    cap: int,
    failures: int,
    dry_run: bool,
) -> FreshRig:
    config = cap_config(cap=cap)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "number": ISSUE,
        "title": "Fix search",
        "url": "https://example.test/issues/123",
        "status": "dispatch_failed",
    }
    if failures:
        entry["dispatch_failed_at"] = recent_stamps(failures)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(ISSUE)] = entry
        save_state(paths.state_file, state)
    gh = FakeGitHub(repo_root=tmp_path)
    gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)
    return FreshRig(app=app, paths=paths, config=config, gh=gh)


def issue_entry(paths: RuntimePaths) -> dict[str, Any]:
    return load_state(paths.state_file)["issues"][str(ISSUE)]


def make_dead_worker(tmp_path: Path, *, pid: int | None = DEAD_PID) -> WorkerView:
    return WorkerView(
        adapter_kind="devin",
        issue_number=ISSUE,
        repo_key="",
        pid=pid,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        process_start_time=1.0 if pid is not None else None,
        log_path=str(tmp_path / "issue-123.log"),
        worktree_path=str(tmp_path / "wt" / "issue-123"),
        error=None,
        failure_kind=None,
        reclaimed=None,
        branch=BRANCH,
    )


def restore_dead_reworker(
    paths: RuntimePaths,
    gh: FakeGitHub,
    config: OrchestratorConfig,
    worker: WorkerView,
    *,
    failure_kind: str | None = None,
) -> None:
    _reap_restore_rework_requested(
        paths.state_file,
        gh,
        config,
        {ISSUE: list(gh.prs)},
        worker,
        failure_kind=failure_kind,
        repo_root=None,
        write_gate=WriteGate(
            dry_run=False,
            state_path=paths.state_file,
            repo="charlie-work",
        ),
    )


def seed_direct_state(state_file: Path, entry: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with state_lock(state_file):
        state = load_state(state_file)
        state["issues"][str(ISSUE)] = {"number": ISSUE, **entry}
        save_state(state_file, state)


def direct_write_gate(state_file: Path) -> WriteGate:
    return WriteGate(dry_run=False, state_path=state_file, repo="charlie-work")


def record_rework_failed_launch(
    state_file: Path,
    *,
    failure_kind: str | None,
    redispatch: int = 0,
    blocked: int = 0,
    cap: int = 3,
) -> LaunchFailureOutcome:
    """Drive ``record_failed_launch`` with the Rework lane's declared inputs."""
    entry: dict[str, Any] = {"number": ISSUE, "status": "rework_requested"}
    if redispatch:
        entry["redispatch_at"] = recent_stamps(redispatch)
    if blocked:
        entry["blocked_environment_at"] = recent_stamps(blocked)
    state = load_state(state_file)
    state["issues"][str(ISSUE)] = dict(entry)
    failed = SessionDispatchResult(
        issue_number=ISSUE,
        issue_title="Fix search",
        prompt_path="rework-prompt.md",
        branch_name=BRANCH,
        adapter="command",
        ok=False,
        error="launch failed",
        failure_kind=failure_kind,
        pid=DEAD_PID,
    )
    return record_failed_launch(
        direct_write_gate(state_file),
        state,
        entry,
        failed_result=failed,
        issue_number=ISSUE,
        now=datetime.now(UTC),
        window_minutes=WINDOW_MINUTES,
        max_auto_redispatch=cap,
        max_reaps=0,
        try_reap=lambda: False,
        recent_attempts=None,
        rework=True,
        save_inline=True,
        clear_stale_escalation=False,
        escalation_carries_entry=False,
        z_stamps=True,
        restored_status="rework_requested",
        previous_status="rework_requested",
        cap_reason="redispatch_cap_exceeded",
    )
