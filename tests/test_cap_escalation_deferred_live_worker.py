from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from _cap_deferral_fixtures import (
    _blocked_environment_cap_app,
    _conflicting_issue_app,
    _dead_pid,
    _events_of_kind,
    _live_worker_fields,
    _no_op_cap_app,
    _wedged_worker_fields,
    _worker_death_cap_app,
)
from _janitor_routing_fixtures import _set_decision
from charlie_work.config import RescueConfig
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.command_result import CommandResult


def test_no_op_cap_escalation_defers_while_worker_live(tmp_path: Path) -> None:
    app, fake_gh = _no_op_cap_app(tmp_path, issue_extra=_live_worker_fields())

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 not in result.data.get("no_op_rework_escalated", [])
    assert 123 in result.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "rework_requested"
    assert "escalation_reason" not in issue
    assert len(issue["redispatch_at"]) == 2
    marker = issue["escalation_deferred_live_worker"]
    assert marker["worker_pid"] == os.getpid()
    assert marker["reason"] == "no_op_rework_cap_exceeded"

    assert _events_of_kind(state, "session_failed_escalated") == []
    deferred_events = _events_of_kind(state, "escalation_deferred_live_worker")
    assert len(deferred_events) == 1
    payload = deferred_events[0]["payload"]
    assert payload["issue_number"] == 123
    assert payload["reason"] == "no_op_rework_cap_exceeded"
    assert payload["worker_pid"] == os.getpid()

    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []


def test_no_op_cap_deferral_emits_once_per_worker(tmp_path: Path) -> None:
    app, _fake_gh = _no_op_cap_app(tmp_path, issue_extra=_live_worker_fields())

    app.dispatch_rework()
    app.dispatch_rework()

    state = load_state(app.paths.state_file)
    assert len(_events_of_kind(state, "escalation_deferred_live_worker")) == 1


def test_no_op_cap_escalates_when_worker_dead(tmp_path: Path) -> None:
    app, fake_gh = _no_op_cap_app(
        tmp_path,
        issue_extra={
            "worker_pid": _dead_pid(),
            "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        },
    )

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 in result.data.get("no_op_rework_escalated", [])
    assert 123 not in result.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "redispatch_cap_exceeded"
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert (123, app.config.labels.operator_queue) in fake_gh.labels_added


def test_no_op_cap_escalates_when_worker_wedged(tmp_path: Path) -> None:
    app, fake_gh = _no_op_cap_app(tmp_path, issue_extra=_wedged_worker_fields())

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 in result.data.get("no_op_rework_escalated", [])

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert (123, app.config.labels.operator_queue) in fake_gh.labels_added


def test_no_op_cap_escalates_after_deferred_worker_exits(tmp_path: Path) -> None:
    app, fake_gh = _no_op_cap_app(tmp_path, issue_extra=_live_worker_fields())

    result1 = app.dispatch_rework()
    assert 123 in result1.data.get("escalation_deferred_live_worker", [])

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"]["worker_pid"] = _dead_pid()
        save_state(app.paths.state_file, state)

    result2 = app.dispatch_rework()
    assert 123 in result2.data.get("no_op_rework_escalated", [])
    assert 123 not in result2.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "redispatch_cap_exceeded"
    assert len(issue["redispatch_at"]) == 3
    assert (123, app.config.labels.operator_queue) in fake_gh.labels_added


def test_conflict_cap_escalation_defers_while_worker_live(tmp_path: Path) -> None:
    app = _conflicting_issue_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True
    labels_after_route = list(app.gh.labels_added)

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"].update(_live_worker_fields())
        save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)

    assert result2.ok is True
    assert result2.data.get("escalation_deferred_live_worker") is True
    assert result2.data.get("escalated") is not True

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "rework_requested"
    assert "escalation_reason" not in issue
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    marker = issue["escalation_deferred_live_worker"]
    assert marker["worker_pid"] == os.getpid()
    assert marker["reason"] == "conflict_rework_attempts_cap_exceeded"

    assert _events_of_kind(state, "janitor_rework_escalated") == []
    assert len(_events_of_kind(state, "escalation_deferred_live_worker")) == 1
    assert app.gh.labels_added == labels_after_route


def test_conflict_cap_escalates_when_worker_dead(tmp_path: Path) -> None:
    app = _conflicting_issue_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"]["worker_pid"] = _dead_pid()
        state["issues"]["123"]["dispatched_at"] = (
            datetime.now(UTC).isoformat().replace("+00:00", "Z")
        )
        save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == ("conflict_rework_attempts_cap_exceeded")
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert len(_events_of_kind(state, "janitor_rework_escalated")) == 1
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added


def test_conflict_cap_escalates_when_worker_wedged(tmp_path: Path) -> None:
    app = _conflicting_issue_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"].update(_wedged_worker_fields())
        save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data["escalated"] is True
    state = load_state(app.paths.state_file)
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert len(_events_of_kind(state, "janitor_rework_escalated")) == 1


def test_conflict_cap_escalates_after_deferred_worker_exits(tmp_path: Path) -> None:
    app = _conflicting_issue_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"].update(_live_worker_fields())
        save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)
    assert result2.data.get("escalation_deferred_live_worker") is True

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"]["worker_pid"] = _dead_pid()
        save_state(app.paths.state_file, state)

    result3 = app.review(456)
    assert result3.ok is False
    assert result3.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert len(_events_of_kind(state, "janitor_rework_escalated")) == 1
    assert len(_events_of_kind(state, "escalation_deferred_live_worker")) == 1


def test_conflict_cap_deferral_suppresses_rescue_too(tmp_path: Path) -> None:
    app = _conflicting_issue_app(tmp_path, rescue=RescueConfig(enabled=True))
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"].update(_live_worker_fields())
        save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)

    assert result2.ok is True
    assert result2.data.get("escalation_deferred_live_worker") is True
    assert result2.data.get("rescue_dispatched") is not True

    state = load_state(app.paths.state_file)
    assert "rescue_attempted" not in state["prs"]["456"]
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert _events_of_kind(state, "rescue_dispatched") == []
    assert _events_of_kind(state, "janitor_rework_escalated") == []


def test_worker_death_cap_escalation_defers_while_worker_live(tmp_path: Path) -> None:
    app, fake_gh = _worker_death_cap_app(tmp_path, issue_extra=_live_worker_fields())

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 not in result.data.get("worker_death_escalated", [])
    assert 123 in result.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "rework_requested"
    assert "escalation_reason" not in issue
    marker = issue["escalation_deferred_live_worker"]
    assert marker["worker_pid"] == os.getpid()
    assert marker["reason"] == "worker_death_loop"

    assert _events_of_kind(state, "session_failed_escalated") == []
    deferred_events = _events_of_kind(state, "escalation_deferred_live_worker")
    assert len(deferred_events) == 1
    assert deferred_events[0]["payload"]["reason"] == "worker_death_loop"
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []


def test_worker_death_cap_escalates_when_worker_dead(tmp_path: Path) -> None:
    app, fake_gh = _worker_death_cap_app(
        tmp_path,
        issue_extra={
            "worker_pid": _dead_pid(),
            "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        },
    )

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 in result.data.get("worker_death_escalated", [])
    assert 123 not in result.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "worker_death_loop"
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert (123, app.config.labels.operator_queue) in fake_gh.labels_added


def test_blocked_environment_cap_defers_while_worker_live(tmp_path: Path) -> None:
    app, fake_gh = _blocked_environment_cap_app(tmp_path, issue_extra=_live_worker_fields())

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 not in result.data.get("blocked_environment_escalated", [])
    assert 123 in result.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "rework_requested"
    assert "escalation_reason" not in issue
    marker = issue["escalation_deferred_live_worker"]
    assert marker["worker_pid"] == os.getpid()
    assert marker["reason"] == "dispatch_blocked_environment"

    assert _events_of_kind(state, "session_failed_escalated") == []
    deferred_events = _events_of_kind(state, "escalation_deferred_live_worker")
    assert len(deferred_events) == 1
    assert deferred_events[0]["payload"]["reason"] == "dispatch_blocked_environment"
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []


def test_blocked_environment_cap_escalates_when_worker_dead(tmp_path: Path) -> None:
    app, fake_gh = _blocked_environment_cap_app(
        tmp_path,
        issue_extra={
            "worker_pid": _dead_pid(),
            "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        },
    )

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 in result.data.get("blocked_environment_escalated", [])
    assert 123 not in result.data.get("escalation_deferred_live_worker", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == "dispatch_blocked_environment"
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert (123, app.config.labels.operator_queue) in fake_gh.labels_added


def test_dry_run_reports_deferral_without_writing_marker_or_event(tmp_path: Path) -> None:
    app, _fake_gh = _no_op_cap_app(tmp_path, issue_extra=_live_worker_fields(), dry_run=True)

    result = app.dispatch_rework()

    assert result.ok is True
    assert 123 in result.data.get("escalation_deferred_live_worker", [])
    assert 123 not in result.data.get("no_op_rework_escalated", [])

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "rework_requested"
    assert "escalation_deferred_live_worker" not in issue
    assert _events_of_kind(state, "escalation_deferred_live_worker") == []
    assert _events_of_kind(state, "session_failed_escalated") == []


def test_deferral_re_emits_for_new_worker_identity(tmp_path: Path) -> None:
    app, _fake_gh = _no_op_cap_app(tmp_path, issue_extra=_live_worker_fields())

    app.dispatch_rework()
    state = load_state(app.paths.state_file)
    assert len(_events_of_kind(state, "escalation_deferred_live_worker")) == 1

    replacement = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        with state_lock(app.paths.state_file):
            state = load_state(app.paths.state_file)
            state["issues"]["123"]["worker_pid"] = replacement.pid
            state["issues"]["123"]["dispatched_at"] = (
                datetime.now(UTC).isoformat().replace("+00:00", "Z")
            )
            save_state(app.paths.state_file, state)

        app.dispatch_rework()
    finally:
        replacement.kill()
        replacement.wait()

    state = load_state(app.paths.state_file)
    deferred_events = _events_of_kind(state, "escalation_deferred_live_worker")
    assert len(deferred_events) == 2
    assert deferred_events[-1]["payload"]["worker_pid"] == replacement.pid
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert _events_of_kind(state, "session_failed_escalated") == []


def test_unescalate_clears_deferral_marker(tmp_path: Path) -> None:
    app, _fake_gh = _no_op_cap_app(
        tmp_path,
        issue_extra={
            "status": "escalated",
            "escalation_reason": "redispatch_cap_exceeded",
            "escalation_deferred_live_worker": {
                "worker_pid": _dead_pid(),
                "source": "state",
                "session_started_at": "2020-01-01T00:00:00+00:00",
                "reason": "no_op_rework_cap_exceeded",
                "at": "2020-01-01T00:00:00+00:00",
            },
        },
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"]["status"] = "escalated"
        state["prs"]["456"]["escalation_reason"] = "redispatch_cap_exceeded"
        save_state(app.paths.state_file, state)

    result = app.unescalate(pr_number=456)

    assert result.ok is True
    assert result.data["changed"] is True
    issue = load_state(app.paths.state_file)["issues"]["123"]
    assert "escalation_deferred_live_worker" not in issue
    assert issue["status"] != "escalated"


def test_janitor_cap_deferral_does_not_flip_route_candidate_to_reviewing(
    tmp_path: Path,
) -> None:
    app = _conflicting_issue_app(tmp_path)
    _set_decision(app, 456, "request_changes")
    app.gh.pr_head_shas[456] = "sha-cycle-2"
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
            **_live_worker_fields(),
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-reviewed",
            "conflict_rework_attempts": 1,
            "conflict_rework_attempts_last_head": "sha-cycle-1",
        }
        save_state(app.paths.state_file, state)

    routed, review_result = app._route_rework_candidate_to_review(123, 456, "sha-reviewed")

    assert routed is False
    assert review_result.ok is True
    assert review_result.data.get("escalation_deferred_live_worker") is True
    assert not review_result.data.get("routed_to_rework")

    state = load_state(app.paths.state_file)
    issue = state["issues"]["123"]
    assert issue["status"] == "rework_requested"
    assert "escalation_reason" not in issue
    assert _events_of_kind(state, "janitor_rework_escalated") == []
    deferred_events = _events_of_kind(state, "escalation_deferred_live_worker")
    assert len(deferred_events) == 1
    assert deferred_events[0]["payload"]["reason"] == "conflict_rework_attempts_cap_exceeded"
    pushed_events = _events_of_kind(state, "rework_already_pushed")
    assert len(pushed_events) == 1
    assert pushed_events[0]["payload"]["routed"] is False


def test_orphan_drain_does_not_report_deferral_as_routed_to_review(
    tmp_path: Path, monkeypatch
) -> None:
    from _orphan_sweep_fixtures import _dead_worker_rework_bed, _run_orphan_sweep

    config, paths, fake_gh, _dispatched_at = _dead_worker_rework_bed(tmp_path)
    fake_gh.prs[0]["headRefOid"] = "def456"

    def deferred_review(_pr_number: int) -> CommandResult:
        return CommandResult(
            True,
            "rework cap escalation deferred: worker still live",
            {"pr": 100, "issue": 207, "escalation_deferred_live_worker": True},
        )

    _run_orphan_sweep(
        tmp_path, paths, config, fake_gh, review_callback=deferred_review, monkeypatch=monkeypatch
    )

    state = load_state(paths.state_file)
    issue = state["issues"]["207"]
    assert issue["status"] == "dispatched"
    assert _events_of_kind(state, "orphaned_worker_routed_to_review") == []
    drift_events = _events_of_kind(state, "orphaned_worker_drift")
    assert len(drift_events) == 1
    assert drift_events[0]["payload"]["routed"] is False
    assert drift_events[0]["payload"]["issue_number"] == 207
