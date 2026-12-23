from __future__ import annotations

from pathlib import Path

from _janitor_routing_fixtures import _conflicting_app, _set_decision
from charlie_work.config import ReviewConfig
from charlie_work.state import load_state, save_state, state_lock


def test_conflict_rework_cap_escalation_records_worker_launched_false(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(tmp_path, review=ReviewConfig(max_conflict_rework_attempts=1))
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)
    assert result2.ok is False
    assert result2.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["worker_launched"] is False

    escalated_events = [e for e in state["events"] if e["kind"] == "janitor_rework_escalated"]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["worker_launched"] is False


def test_conflict_rework_cap_escalation_records_worker_launched_true(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(tmp_path, review=ReviewConfig(max_conflict_rework_attempts=1))
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            **state["issues"]["123"],
            "dispatched_at": "2026-08-20T00:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)
    assert result2.ok is False
    assert result2.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["worker_launched"] is True

    escalated_events = [e for e in state["events"] if e["kind"] == "janitor_rework_escalated"]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["worker_launched"] is True
