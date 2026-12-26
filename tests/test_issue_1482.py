from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state, state_lock

from _unescalate_fixtures import _app


def test_sweep_resets_linked_pr_status_to_passive_open(tmp_path: Path) -> None:
    app = _app(tmp_path)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "dead_dispatched_worker_reap",
            "request_changes_count": 2,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "dead_dispatched_worker_reap",
            "reason_class": "mechanical",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["status"] == PASSIVE_OPEN_STATUS
    assert "escalation_reason" not in pr_456
    assert "escalation_reasons_seen" not in pr_456
    assert pr_456["request_changes_count"] == 2
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS


@pytest.mark.parametrize("terminal_status", ["merged", "closed"])
def test_sweep_does_not_revert_pr_that_became_terminal_in_pre_lock_window(
    tmp_path: Path, terminal_status: str
) -> None:
    app = _app(tmp_path)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            "reason_class": "mechanical",
        }
        save_state(app.paths.state_file, state)

    original_pr_view = app.gh.pr_view

    def _racing_pr_view(number: int) -> dict:
        with state_lock(app.paths.state_file):
            racing_state = load_state(app.paths.state_file)
            racing_pr = racing_state["prs"].get(str(number))
            if isinstance(racing_pr, dict):
                racing_pr["status"] = terminal_status
            save_state(app.paths.state_file, racing_state)
        return original_pr_view(number)

    app.gh.pr_view = _racing_pr_view

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["status"] == terminal_status
    assert pr_456["status"] != PASSIVE_OPEN_STATUS
    assert "escalation_reason" not in pr_456
    assert "escalation_reasons_seen" not in pr_456


def test_operator_and_automated_doors_agree_on_pr_status_reset_target(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)

    def _seed() -> None:
        with state_lock(app.paths.state_file):
            state = load_state(app.paths.state_file)
            state["prs"]["456"] = {
                "number": 456,
                "issue_number": 123,
                "status": "escalated",
                "escalation_reason": "session_failed_escalated",
            }
            state["issues"]["123"] = {
                "number": 123,
                "status": "escalated",
                "escalation_reason": "session_failed_escalated",
                "reason_class": "mechanical",
            }
            save_state(app.paths.state_file, state)

    _seed()
    op_result = app.unescalate(pr_number=456)
    assert op_result.ok and op_result.data["changed"] is True
    operator_pr_status = load_state(app.paths.state_file)["prs"]["456"]["status"]

    _seed()
    app._maybe_deescalate_mechanical()
    automated_pr_status = load_state(app.paths.state_file)["prs"]["456"]["status"]

    assert operator_pr_status == PASSIVE_OPEN_STATUS
    assert automated_pr_status == PASSIVE_OPEN_STATUS
    assert operator_pr_status == automated_pr_status
