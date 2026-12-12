"""Smoke tests for the local merge gate's write journal."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work.state import load_state_locked
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (  # noqa: E402
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
)
from _local_gate_journal import SimulatedCrash, install_gate_journal


@pytest.fixture
def lane_repo() -> Path:
    """Real git repo under the system temp dir (same shape as the attach-failure lane)."""
    return Path(tempfile.mkdtemp(prefix="cw-gate-journal-"))


@pytest.fixture
def gate(lane_repo: Path) -> OrchestratorApp:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    return app


def test_journal_records_a_launch_pass(
    gate: OrchestratorApp, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    journal = install_gate_journal(monkeypatch, fake_host)

    results = gate._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert journal.ops() == ["save", "launch", "save"]
    first_save, launch_save = journal.saves()
    assert first_save.pr_number is None
    assert first_save.event_kinds == ("local_suite_selection_unavailable",)
    assert launch_save.pr_number == 7
    assert launch_save.status == "approved"
    assert launch_save.event_kinds == ("local_suite_launched",)
    assert launch_save.changed["local_suite_pid"] == UNALLOCATABLE_PID
    assert len(journal.launch.calls) == 1


def test_crash_before_stops_the_pass_before_the_launch(
    gate: OrchestratorApp, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    journal = install_gate_journal(monkeypatch, fake_host)
    journal.crash_before(2)

    with pytest.raises(SimulatedCrash):
        gate._local_merge_approved()

    assert journal.ops() == ["save"]
    assert journal.launch.calls == []
    record = load_state_locked(gate.paths.state_file)["prs"]["7"]
    assert "local_suite_pid" not in record
