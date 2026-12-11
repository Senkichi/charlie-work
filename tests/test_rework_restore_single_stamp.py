"""A Rework launch stamps ``redispatch_at`` once; the dead-session restore of
that same Worker must not stamp it again, so one launch-and-death cycle is not
a no-op."""

from __future__ import annotations

import dataclasses
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from _dead_session_fixtures import _write_flat_review_decision
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

ISSUE, PR, HEAD = 123, 456, "sha-abc123"


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _dispatch(app: OrchestratorApp) -> Any:
    import charlie_work.host as host_pkg
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.host.fakes import FakeWorkerLauncher

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=r.issue_number,
                issue_title=r.issue_title,
                prompt_path=str(r.prompt_path),
                branch_name=r.branch_name,
                adapter="command",
                ok=True,
                pid=99999,
                process_start_time=datetime.now(UTC).isoformat(),
            )
            for r in requests
        ]

    ports = dataclasses.replace(
        host_pkg.current(), worker_launch=FakeWorkerLauncher([fake_dispatch_sessions])
    )
    with (
        patch.object(host_pkg, "_ACTIVE", ports),
        patch("charlie_work.process_utils._enumerate_child_pids", lambda _pid: []),
    ):
        return app.dispatch_rework()


def test_one_launch_and_one_death_is_not_a_no_op(tmp_path: Path) -> None:
    from charlie_work.dead_worker_sweep.effects_rework import _reap_restore_rework_requested
    from charlie_work.worker import WorkerView

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=3, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(repo_root=tmp_path)
    gh.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(ISSUE)] = {
            "number": ISSUE,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "branch_name": "agent/issue-123-fix-search",
        }
        state["prs"][str(PR)] = {
            "number": PR,
            "issue_number": ISSUE,
            "decision": "request_changes",
            "reviewed_head_sha": HEAD,
        }
        save_state(paths.state_file, state)
    _write_flat_review_decision(paths, PR, "request_changes", HEAD)
    (paths.prs / f"pr-{PR}" / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")
    app = OrchestratorApp(tmp_path, paths, config, gh)

    # Launch: the real Rework dispatch stamps redispatch_at once.
    _dispatch(app)
    entry = load_state(paths.state_file)["issues"][str(ISSUE)]
    assert entry["status"] == "dispatched"
    assert len(entry["redispatch_at"]) == 1

    # Death: the dead-session restore of that Worker, an ordinary crash.
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=ISSUE,
        repo_key="",
        pid=None,
        started_at=_now(),
        process_start_time=None,
        log_path=str(tmp_path / "issue-123.log"),
        worktree_path=str(tmp_path / "wt" / "issue-123"),
        error=None,
        failure_kind=None,
        reclaimed=None,
        branch="agent/issue-123-fix-search",
    )
    _reap_restore_rework_requested(
        paths.state_file,
        gh,
        config,
        {ISSUE: list(gh.prs)},
        worker,
        failure_kind=None,
        repo_root=None,
        write_gate=_wg(paths.state_file),
    )

    entry = load_state(paths.state_file)["issues"][str(ISSUE)]
    assert entry["status"] == "rework_requested"
    assert len(entry["worker_death_at"]) == 1
    # One attempt, one death: no no-op may be recorded.
    assert len(entry["redispatch_at"]) == 1, entry["redispatch_at"]
