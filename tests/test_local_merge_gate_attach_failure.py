from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from charlie_work.orchestration import local_merge_gate
from charlie_work.state import load_state_locked
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (  # noqa: E402
    _adopt_and_approve,
    _events_of_kind,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
)
from _local_gate_journal import install_fake_launch


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-attach-"))


@pytest.fixture
def gate(lane_repo: Path, monkeypatch: pytest.MonkeyPatch) -> OrchestratorApp:
    install_fake_launch(monkeypatch, write_pid_file=False)
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    return app


def _record(app: OrchestratorApp) -> dict[str, Any]:
    return load_state_locked(app.paths.state_file)["prs"]["7"]


def test_relaunch_attach_failure_escalates(
    gate: OrchestratorApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert gate._local_merge_approved()[0]["outcome"] == "suite_launched"
    assert gate._local_merge_approved()[0]["reason"] == "orphaned_gate"
    assert _record(gate)["local_suite_orphan_count"] == 1

    real_attach = local_merge_gate.ensure_branch_worktree
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", lambda *a, **k: None)
    entry = gate._local_merge_approved()[0]
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", real_attach)

    record = _record(gate)
    assert entry["outcome"] == "error"
    assert record["status"] == "escalated", (
        "a failed relaunch left the record approved and unclaimed, so the next "
        "pass would relaunch it as new with every relaunch counter at 0"
    )
    assert record["escalation_reason"] == "local_merge_error"
    failed = _events_of_kind(gate, "local_merge_failed")
    assert len(failed) == 1
    assert "orphaned_gate relaunch" in failed[0]["payload"]["detail"]

    gate._local_merge_approved()
    assert len(_events_of_kind(gate, "local_suite_launched")) == 2


def test_first_launch_attach_failure_retries(
    gate: OrchestratorApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_attach = local_merge_gate.ensure_branch_worktree
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", lambda *a, **k: None)
    entry = gate._local_merge_approved()[0]
    monkeypatch.setattr(local_merge_gate, "ensure_branch_worktree", real_attach)

    assert entry["outcome"] == "error"
    assert entry["detail"] == "could not attach a worktree for 'agent/issue-7-x'"
    assert _record(gate)["status"] == "approved"
    assert not _events_of_kind(gate, "local_merge_failed")

    assert gate._local_merge_approved()[0]["outcome"] == "suite_launched"
