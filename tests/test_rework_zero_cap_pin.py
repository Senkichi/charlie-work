from __future__ import annotations

import sys
from pathlib import Path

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


def test_zero_cap_escalates_every_rework_candidate_before_launch(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "print('ok')")),
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=0, redispatch_window_minutes=240),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.dispatch_rework()

    assert result.data["selected_count"] == 0, result.data
    assert result.data.get("sessions", []) == [], result.data
    assert result.data["blocked_environment_escalated"] == [123], result.data
    entry = load_state(paths.state_file)["issues"]["123"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "dispatch_blocked_environment"
    assert entry["reason_class"] == "mechanical"
    assert not entry.get("blocked_environment_at")
    assert not entry.get("redispatch_at")
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
