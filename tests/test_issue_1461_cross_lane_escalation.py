from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _janitor_routing_fixtures import _conflicting_app, _set_decision
from charlie_work.config import ReviewConfig
from charlie_work.escalation import _escalate_issue
from charlie_work.state import clear_escalation, load_state, save_state
from charlie_work.workflow import OrchestratorApp


def test_escalate_issue_appends_reason_to_seen_on_issue_and_pr() -> None:
    state: dict[str, Any] = {
        "issues": {"1": {"number": 1}},
        "prs": {"10": {"number": 10, "issue_number": 1}},
    }
    state = _escalate_issue(
        state,
        1,
        reason="conflict_rework_attempts_cap_exceeded",
        reason_class="mechanical",
        pr_number=10,
    )
    assert state["issues"]["1"]["escalation_reasons_seen"] == [
        "conflict_rework_attempts_cap_exceeded"
    ]
    assert state["prs"]["10"]["escalation_reasons_seen"] == [
        "conflict_rework_attempts_cap_exceeded"
    ]


def test_escalate_issue_appends_distinct_reasons_without_duplicates() -> None:
    state: dict[str, Any] = {"issues": {"1": {"number": 1}}, "prs": {}}
    state = _escalate_issue(state, 1, reason="reason_a", reason_class="mechanical")
    state = _escalate_issue(state, 1, reason="reason_b", reason_class="mechanical")
    state = _escalate_issue(state, 1, reason="reason_a", reason_class="mechanical")
    assert state["issues"]["1"]["escalation_reasons_seen"] == ["reason_a", "reason_b"]


def test_escalate_issue_does_not_reset_terminal_since_on_same_reason_reescalation() -> None:
    old_ts = "2020-01-01T00:00:00Z"
    state: dict[str, Any] = {
        "issues": {
            "1": {
                "number": 1,
                "terminal_since": old_ts,
                "escalation_reasons_seen": ["same_reason"],
            }
        },
        "prs": {},
    }
    state = _escalate_issue(state, 1, reason="same_reason", reason_class="mechanical")
    assert state["issues"]["1"]["terminal_since"] == old_ts


def test_escalate_issue_resets_terminal_since_on_new_reason() -> None:
    old_ts = "2020-01-01T00:00:00Z"
    state: dict[str, Any] = {
        "issues": {
            "1": {"number": 1, "terminal_since": old_ts, "escalation_reasons_seen": ["old_reason"]}
        },
        "prs": {},
    }
    before = datetime.now(UTC)
    state = _escalate_issue(state, 1, reason="new_reason", reason_class="mechanical")
    after = datetime.now(UTC)
    stamped = state["issues"]["1"]["terminal_since"]
    parsed = datetime.fromisoformat(stamped.replace("Z", "+00:00"))
    assert stamped != old_ts
    assert before - timedelta(seconds=1) <= parsed <= after + timedelta(seconds=1)


def test_escalate_issue_resets_terminal_since_after_deescalation_clears_seen() -> None:
    old_ts = "2020-01-01T00:00:00Z"
    state: dict[str, Any] = {
        "issues": {
            "1": {
                "number": 1,
                "terminal_since": old_ts,
                "escalation_reason": "same_reason",
                "escalation_reasons_seen": ["same_reason"],
            }
        },
        "prs": {},
    }
    clear_escalation(state["issues"]["1"])
    assert "escalation_reasons_seen" not in state["issues"]["1"]
    before = datetime.now(UTC)
    state = _escalate_issue(state, 1, reason="same_reason", reason_class="mechanical")
    after = datetime.now(UTC)
    stamped = state["issues"]["1"]["terminal_since"]
    parsed = datetime.fromisoformat(stamped.replace("Z", "+00:00"))
    assert stamped != old_ts
    assert before - timedelta(seconds=1) <= parsed <= after + timedelta(seconds=1)


def test_clear_escalation_removes_escalation_reasons_seen() -> None:
    entry: dict[str, Any] = {
        "escalation_reason": "some_reason",
        "reason_class": "mechanical",
        "escalation_reasons_seen": ["some_reason"],
    }
    clear_escalation(entry)
    assert "escalation_reason" not in entry
    assert "reason_class" not in entry
    assert "escalation_reasons_seen" not in entry


def _force_issue_status(app: OrchestratorApp, issue_number: int, status: str | None) -> None:
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get(str(issue_number), {}), "number": issue_number}
    if status is None:
        record.pop("status", None)
    else:
        record["status"] = status
    state["issues"][str(issue_number)] = record
    save_state(app.paths.state_file, state)


def test_janitor_conflict_lane_dedup_survives_cross_lane_clobber(tmp_path: Path) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2),
    )
    _set_decision(app, 456, "request_changes")

    _force_issue_status(app, 123, "reviewing")
    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    _force_issue_status(app, 123, "reviewing")
    result2 = app.review(456)
    assert result2.ok is True

    _force_issue_status(app, 123, "reviewing")
    result3 = app.review(456)
    assert result3.ok is False
    assert result3.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "conflict_rework_attempts_cap_exceeded"
    assert "conflict_rework_attempts_cap_exceeded" in state["issues"]["123"].get(
        "escalation_reasons_seen", []
    )
    conflict_attempts = state["prs"]["456"]["conflict_rework_attempts"]
    escalated_count = sum(
        1 for e in state.get("events", []) if e.get("kind") == "janitor_rework_escalated"
    )
    assert escalated_count == 1

    state = load_state(app.paths.state_file)
    state["issues"]["123"]["escalation_reason"] = "redispatch_cap_exceeded"
    state["prs"]["456"]["escalation_reason"] = "redispatch_cap_exceeded"
    save_state(app.paths.state_file, state)

    _force_issue_status(app, 123, "reviewing")
    result4 = app.review(456)
    assert result4.ok is True
    assert result4.data.get("pass_skipped") is True
    assert result4.data.get("routed_to_rework") is not True

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == conflict_attempts
    escalated_count_after = sum(
        1 for e in state.get("events", []) if e.get("kind") == "janitor_rework_escalated"
    )
    assert escalated_count_after == escalated_count
    assert "conflict_rework_attempts_cap_exceeded" in state["issues"]["123"].get(
        "escalation_reasons_seen", []
    )


def test_unescalate_clears_escalation_reasons_seen(tmp_path: Path) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2),
    )
    _set_decision(app, 456, "request_changes")

    _force_issue_status(app, 123, "reviewing")
    app.review(456)
    _force_issue_status(app, 123, "reviewing")
    app.review(456)
    _force_issue_status(app, 123, "reviewing")
    result = app.review(456)
    assert result.ok is False
    assert result.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert "escalation_reasons_seen" in state["issues"]["123"]
    assert "escalation_reasons_seen" in state["prs"]["456"]

    unescalate_result = app.unescalate(issue_number=123)
    assert unescalate_result.ok is True

    state = load_state(app.paths.state_file)
    assert "escalation_reasons_seen" not in state["issues"].get("123", {})
    assert "escalation_reasons_seen" not in state["prs"].get("456", {})
