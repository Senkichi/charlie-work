from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from _janitor_routing_fixtures import _conflicting_app
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    PostMortemConfig,
    ReviewConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _config(tmp_path: Path, **kwargs: Any) -> OrchestratorConfig:
    return OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
        **kwargs,
    )


def _live_worker_fields() -> dict[str, Any]:
    return {
        "worker_pid": os.getpid(),
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def _wedged_worker_fields() -> dict[str, Any]:
    return {
        "worker_pid": os.getpid(),
        "dispatched_at": "2020-01-01T00:00:00+00:00",
    }


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert proc.pid is not None
    return proc.pid


def _events_of_kind(state: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def _no_op_cap_app(
    tmp_path: Path,
    issue_extra: dict[str, Any] | None = None,
    *,
    dry_run: bool = False,
) -> tuple[OrchestratorApp, FakeGitHub]:
    config = _config(
        tmp_path,
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=2, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": config.labels.needs_rework}]

    fake_gh = ReworkGitHub()
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            "redispatch_at": [now_iso, now_iso],
            **(issue_extra or {}),
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run), fake_gh


def _worker_death_cap_app(
    tmp_path: Path, issue_extra: dict[str, Any] | None = None
) -> tuple[OrchestratorApp, FakeGitHub]:
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return _no_op_cap_app(
        tmp_path,
        issue_extra={"worker_death_at": [now_iso, now_iso], **(issue_extra or {})},
    )


def _blocked_environment_cap_app(
    tmp_path: Path, issue_extra: dict[str, Any] | None = None
) -> tuple[OrchestratorApp, FakeGitHub]:
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return _no_op_cap_app(
        tmp_path,
        issue_extra={"blocked_environment_at": [now_iso, now_iso], **(issue_extra or {})},
    )


def _conflicting_issue_app(tmp_path: Path, **kwargs: Any) -> OrchestratorApp:
    return _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=1),
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
        **kwargs,
    )
