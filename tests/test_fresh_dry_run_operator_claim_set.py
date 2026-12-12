"""Fresh ``dispatch --dry-run`` reads operator claims from its state snapshot."""

from __future__ import annotations

import sys
from pathlib import Path

import charlie_work.workflow as workflow
from _fakes_github import FakeGitHub
from charlie_work.config import DevinConfig, DispatchConfig, OrchestratorConfig, WorkerRoleConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _config() -> OrchestratorConfig:
    return OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "pass")),
        worker=WorkerRoleConfig(harness="command"),
        dispatch=DispatchConfig(host_load_max_pytest_processes=0, host_load_max_pytest_trees=0),
    )


def _ready_issue(number: int, ready_label: str) -> dict:
    return {
        "number": number,
        "title": f"Issue {number}",
        "url": f"https://example.test/issues/{number}",
        "body": f"Issue {number} body",
        "labels": [{"name": ready_label}],
        "state": "OPEN",
    }


def _fake_github(config: OrchestratorConfig) -> FakeGitHub:
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    fake_gh.issues = [_ready_issue(number, config.labels.ready) for number in (100, 101, 102)]
    return fake_gh


def test_fresh_dry_run_reads_the_claim_set_once(tmp_path: Path, monkeypatch) -> None:
    config = _config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _fake_github(config)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    original_load_state_locked = workflow.load_state_locked
    recorded_callers: list[str] = []

    def recording_load_state_locked(path):
        recorded_callers.append(sys._getframe(1).f_code.co_name)
        return original_load_state_locked(path)

    monkeypatch.setattr(workflow, "load_state_locked", recording_load_state_locked)

    result = app.dispatch(limit=5)

    assert result.data["selected_count"] == 3
    assert "_is_dispatchable" not in recorded_callers


def test_fresh_dry_run_still_excludes_an_operator_claimed_issue(tmp_path: Path) -> None:
    config = _config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["101"] = {
            "number": 101,
            "status": "queued",
            "operator_claimed_at": "2026-12-01T00:00:00Z",
        }
        save_state(paths.state_file, state)

    fake_gh = _fake_github(config)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    result = app.dispatch(limit=5)

    session_issue_numbers = [session["issue_number"] for session in result.data["sessions"]]
    assert 101 not in session_issue_numbers
    assert 100 in session_issue_numbers
