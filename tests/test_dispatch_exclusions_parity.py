"""Fresh dry-run and live dispatch agree on each State-cache exclusion."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _fakes_github import FakeGitHub
from charlie_work.command_result import CommandResult
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _iso(minutes_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def _dispatch_with_entry(tmp_path: Path, entry: dict, dry_run: bool) -> CommandResult:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "pass")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=1),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {"number": 123, **entry}
        save_state(paths.state_file, state)

    fake_gh = FakeGitHub()
    # Avoid the open-PR exclusion by closing the default fixture PR.
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run)
    return app.dispatch(limit=1)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "live"])
@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"status": "dispatch_pending", "dispatch_pending_at": _iso(0)}, 0),
        ({"status": "dispatch_pending", "dispatch_pending_at": _iso(48 * 60)}, 1),
        ({"status": "dispatched"}, 1),
        ({"status": "escalated", "escalation_reason": "dispatch_failed_cap_exceeded"}, 0),
        ({"status": "dispatch_failed", "dispatch_failed_at": [_iso(5), _iso(3)]}, 0),
        ({"status": "dispatch_failed", "dispatch_failed_at": [_iso(5)]}, 1),
    ],
    ids=[
        "fresh_dispatch_pending",
        "stale_dispatch_pending",
        "dispatched_without_live_evidence",
        "escalated",
        "dispatch_failed_past_cap",
        "dispatch_failed_at_cap",
    ],
)
def test_dry_run_and_live_dispatch_agree_on_each_state_cache_exclusion(
    tmp_path: Path, entry: dict, expected: int, dry_run: bool
) -> None:
    result = _dispatch_with_entry(tmp_path, entry, dry_run)

    assert result.data["selected_count"] == expected, result.data


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "live"])
def test_dry_run_and_live_dispatch_agree_on_a_live_worker(
    tmp_path: Path, dry_run: bool, monkeypatch
) -> None:
    monkeypatch.setattr(
        "charlie_work.orchestration.dispatch_state._ghost_pid_alive",
        lambda entry, lane: True,
    )

    result = _dispatch_with_entry(
        tmp_path,
        {"status": "dispatched", "worker_pid": 12345},
        dry_run,
    )

    assert result.data["selected_count"] == 0, result.data
