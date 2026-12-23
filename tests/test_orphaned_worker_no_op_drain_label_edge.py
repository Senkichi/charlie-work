from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg

from charlie_work import orphaned_worker_no_op_drain as drain_module
from charlie_work.config import OrchestratorConfig
from charlie_work.labels import TransitionOutcome, TransitionResult
from charlie_work.orphaned_worker_no_op_drain import NoOpReworkRoute, drain_no_op_rework_routes
from charlie_work.state import load_state, save_state
from charlie_work.write_gate import WriteGate


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _drain_throttle_death(tmp_path: Path) -> tuple[dict[str, Any], FakeGitHub, OrchestratorConfig]:
    state_file = tmp_path / "state.json"
    state = load_state(state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "dispatched_at": _iso(-timedelta(hours=1)),
        "redispatch_at": [_iso(-timedelta(minutes=59))],
        "dead_worker_failure_kind": "quota_exhausted",
    }
    save_state(state_file, state)
    gh, config = FakeGitHub(), OrchestratorConfig()
    drain_no_op_rework_routes(
        [NoOpReworkRoute(207, 100, "def456", "dead_worker_with_head_change", "agent/issue-207")],
        gh=gh,
        config=config,
        state_file=state_file,
        write_gate=_wg(state_file),
        sessions_dir=tmp_path,
        repo_root=tmp_path,
        worktrees_dir=None,
        review_callback=None,
        record_review_callback=None,
        enrich_checks_callback=None,
    )
    return load_state(state_file)["issues"]["207"], gh, config


def test_applied_edge_leaves_no_label_error(tmp_path: Path) -> None:
    entry, gh, config = _drain_throttle_death(tmp_path)

    assert entry["status"] == "rework_requested"
    assert entry["redispatch_at"] == []
    assert (207, config.labels.needs_rework) in gh.labels_added
    assert "label_error" not in entry


@pytest.mark.parametrize(
    "outcome", [TransitionOutcome.PARTIAL_FAILURE, TransitionOutcome.NOTHING_CHANGED]
)
def test_non_applied_edge_is_recorded_as_label_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: TransitionOutcome
) -> None:
    failed = [(207, "agent:needs-rework")]
    monkeypatch.setattr(
        WriteGate, "transition", lambda self, *a, **k: TransitionResult(outcome, failed, [])
    )
    entry, _gh, _config = _drain_throttle_death(tmp_path)

    assert entry["status"] == "rework_requested"
    assert entry["label_error"]["edge"] == "rework_requested"
    assert entry["label_error"]["outcome"] == outcome.value
    assert entry["label_error"]["add_failures"] == [[207, "agent:needs-rework"]]


def test_non_applied_edge_goes_through_the_shared_label_error_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = TransitionResult(TransitionOutcome.PARTIAL_FAILURE, [(207, "agent:needs-rework")], [])
    monkeypatch.setattr(WriteGate, "transition", lambda self, *a, **k: failed)
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(drain_module, "_record_issue_label_error", lambda *a: calls.append(a))

    entry, _gh, _config = _drain_throttle_death(tmp_path)

    assert len(calls) == 1
    state_file, write_gate, issue_number, edge, result = calls[0]
    assert Path(state_file) == tmp_path / "state.json"
    assert isinstance(write_gate, WriteGate)
    assert (issue_number, edge, result) == (207, "rework_requested", failed)
    assert entry["status"] == "rework_requested"
    assert "label_error" not in entry
