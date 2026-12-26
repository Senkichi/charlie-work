"""Fresh ``dispatch --dry-run`` must not report "would dispatch" for an issue
the live pass excludes as dispatch-blocked. The live parametrization is the control."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _fakes_github import FakeGitHub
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


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "live"])
@pytest.mark.parametrize(
    "entry",
    [
        {"status": "escalated", "escalation_reason": "dispatch_failed_cap_exceeded"},
        {"status": "dispatch_failed", "dispatch_failed_at": [_iso(5), _iso(3)]},
    ],
    ids=["escalated", "dispatch_failed_past_cap"],
)
def test_fresh_dry_run_matches_live_dispatch_blocked_exclusion(
    tmp_path: Path, entry: dict, dry_run: bool
) -> None:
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
    result = app.dispatch(limit=1)
    assert result.data["selected_count"] == 0, result.data
