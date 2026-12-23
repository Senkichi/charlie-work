from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub, FakeGitHubWithMissingRequiredAndRuns
from _stale_checks_fixtures import (
    _STALE_HEAD,
    _app_with_conflict_and_missing_checks,
    _events,
    _stale_checks_config,
    _stale_updated_at,
)


class FakeGitHubMissingChecksAndConflict(FakeGitHubWithMissingRequiredAndRuns):
    def __init__(self, runs: list[dict[str, Any]] | None) -> None:
        super().__init__(runs=runs)
        self.prs[0]["mergeable"] = "CONFLICTING"


def _stale_checks_events(state: dict[str, Any]) -> list[dict[str, Any]]:
    return _events(state, "ci_retriggered_stale_checks")


def test_retrigger_skipped_for_conflicting_pr_routes_to_conflict_rework(
    tmp_path: Path,
) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, mergeable="CONFLICTING")

    result = app.review(456)

    assert result.ok is False
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []
    state = load_state(app.paths.state_file)
    assert "stale_checks_retrigger_attempts" not in state["prs"]["456"]
    assert len(_stale_checks_events(state)) == 0
    skip_events = _events(state, "ci_retrigger_skipped_conflicting")
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["pr_number"] == 456
    assert skip_events[0]["payload"]["issue_number"] == 123
    assert skip_events[0]["payload"]["head_sha"] == _STALE_HEAD
    assert state["prs"]["456"]["ci_retrigger_skipped_conflicting_head"] == _STALE_HEAD
    assert result.message.startswith("janitor gate blocked PR #456")


def test_conflicting_skip_event_deduped_per_head(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, mergeable="CONFLICTING")

    app.review(456)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "ci_retrigger_skipped_conflicting")) == 1

    app.review(456)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "ci_retrigger_skipped_conflicting")) == 1


def test_retrigger_fires_for_mergeable_pr_regression_guard(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, mergeable="MERGEABLE")

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("stale_checks_retriggered") is True
    assert app.gh.pr_close_calls == [456]
    assert app.gh.pr_reopen_calls == [456]
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 1
    events = _stale_checks_events(state)
    assert len(events) == 1
    assert events[0]["payload"]["method"] == "close_reopen"
    assert events[0]["payload"]["attempt"] == 1
    assert _events(state, "ci_retrigger_skipped_conflicting") == []


def test_retrigger_deferred_for_unknown_mergeable(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, mergeable="UNKNOWN")

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("stale_checks_retriggered") is None
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []
    state = load_state(app.paths.state_file)
    assert "stale_checks_retrigger_attempts" not in state["prs"]["456"]
    assert _events(state, "ci_retrigger_skipped_conflicting") == []
    assert len(_stale_checks_events(state)) == 0
    assert result.message.startswith("janitor gate blocked PR #456")


def test_retrigger_not_triggered_without_ci_run_never_created_head(tmp_path: Path) -> None:
    config = _stale_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "dispatched"}
        save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("stale_checks_retriggered") is None
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []
    state = load_state(app.paths.state_file)
    assert "stale_checks_retrigger_attempts" not in state["prs"]["456"]
    assert result.message.startswith("janitor gate blocked PR #456")


def test_retrigger_not_triggered_when_runs_pending_not_missing(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, runs=[{"id": 1, "status": "queued"}])

    result = app.review(456)

    assert result.ok is False
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []
    assert result.message.startswith("janitor gate blocked PR #456")


def test_escalated_branch_never_calls_retrigger_action(tmp_path: Path) -> None:
    config = _stale_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithMissingRequiredAndRuns(runs=[])
    fake_gh.prs[0]["headRefOid"] = _STALE_HEAD
    fake_gh.prs[0]["updatedAt"] = _stale_updated_at()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": [],
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(paths.state_file, state)

    result = app.review(456)

    assert result.ok is True
    assert result.data.get("pass_skipped") is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["ci_run_never_created_head"] == _STALE_HEAD
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []
    assert "stale_checks_retrigger_attempts" not in state["prs"]["456"]
    assert len(_stale_checks_events(state)) == 0


def test_retrigger_attempt_counter_and_grace_wait_sequence(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(
        tmp_path, stale_checks_grace_minutes=15, stale_checks_max_retriggers=3
    )

    result1 = app.review(456)
    assert result1.data.get("stale_checks_retriggered") is True
    assert app.gh.pr_close_calls == [456]
    assert app.gh.pr_reopen_calls == [456]
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 1
    first_retrigger_at = state["prs"]["456"]["stale_checks_last_retrigger_at"]
    assert first_retrigger_at

    result2 = app.review(456)
    assert result2.ok is False
    assert result2.data.get("stale_checks_retriggered") is None
    assert app.gh.pr_close_calls == [456]
    assert app.gh.pr_reopen_calls == [456]
    assert app.gh.push_empty_commit_calls == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 1
    assert state["prs"]["456"]["stale_checks_last_retrigger_at"] == first_retrigger_at
    assert len(_stale_checks_events(state)) == 1

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        backdated = (datetime.now(UTC) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        state["prs"]["456"]["stale_checks_last_retrigger_at"] = backdated
        save_state(app.paths.state_file, state)

    result3 = app.review(456)
    assert result3.data.get("stale_checks_retriggered") is True
    assert app.gh.pr_close_calls == [456, 456]
    assert app.gh.pr_reopen_calls == [456, 456]
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 2
    assert state["prs"]["456"]["stale_checks_last_retrigger_at"] != backdated
    assert len(_stale_checks_events(state)) == 2


def test_close_reopen_failure_falls_back_to_empty_commit_same_counter(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path)
    app.gh.pr_close_ok = False

    result = app.review(456)

    assert result.data.get("stale_checks_retriggered") is True
    assert result.data.get("stale_checks_retrigger_method") == "empty_commit"
    assert app.gh.pr_close_calls == [456]
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == ["agent/issue-123-fix-search"]
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 1
    events = _stale_checks_events(state)
    assert len(events) == 1
    assert events[0]["payload"]["method"] == "empty_commit"


def test_reopen_failure_falls_back_to_empty_commit(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path)
    app.gh.pr_reopen_ok = False

    result = app.review(456)

    assert result.data.get("stale_checks_retriggered") is True
    assert result.data.get("stale_checks_retrigger_method") == "empty_commit"
    assert app.gh.pr_close_calls == [456]
    assert app.gh.pr_reopen_calls == [456]
    assert app.gh.push_empty_commit_calls == ["agent/issue-123-fix-search"]
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 1


def test_total_mechanical_failure_does_not_consume_attempt(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path)
    app.gh.pr_close_ok = False
    app.gh.push_empty_commit_ok = False

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("stale_checks_retriggered") is None
    state = load_state(app.paths.state_file)
    assert "stale_checks_retrigger_attempts" not in state["prs"]["456"]
    assert len(_stale_checks_events(state)) == 0


def test_exhausted_bound_makes_zero_mechanical_calls(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, stale_checks_max_retriggers=2)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": [],
            "ci_run_never_created_head": _STALE_HEAD,
            "stale_checks_retrigger_attempts": 2,
            "stale_checks_last_retrigger_at": (
                (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            ),
        }
        save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("stale_checks_retriggered") is None
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 2
    assert result.data.get("stale_checks_retrigger_exhausted") is True
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "stale_checks_retrigger_exhausted"
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert state["prs"]["456"]["status"] == "escalated"


def test_exhausted_bound_escalates_to_operator_queue(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, stale_checks_max_retriggers=1)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": [],
            "ci_run_never_created_head": _STALE_HEAD,
            "stale_checks_retrigger_attempts": 1,
            "stale_checks_last_retrigger_at": (
                (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            ),
        }
        save_state(app.paths.state_file, state)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("stale_checks_retrigger_exhausted") is True
    assert result.data.get("label_error") is None
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "stale_checks_retrigger_exhausted"
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["prs"]["456"]["escalation_reason"] == "stale_checks_retrigger_exhausted"

    events = _events(state, "stale_checks_retrigger_exhausted")
    assert len(events) == 1
    assert events[0]["payload"]["pr_number"] == 456
    assert events[0]["payload"]["issue_number"] == 123
    assert events[0]["payload"]["head_sha"] == _STALE_HEAD
    assert events[0]["payload"]["attempts"] == 1
    assert events[0]["payload"]["max_retriggers"] == 1
    assert app.gh.pr_close_calls == []
    assert app.gh.pr_reopen_calls == []
    assert app.gh.push_empty_commit_calls == []


def test_exhaustion_guard_skips_when_already_escalated_for_this_reason(tmp_path: Path) -> None:
    config = _stale_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "stale_checks_retrigger_exhausted",
            "reason_class": "mechanical",
            "escalation_reasons_seen": ["stale_checks_retrigger_exhausted"],
        }
        save_state(app.paths.state_file, state)

    result = app._escalate_stale_checks_exhaustion(
        pr_number=456,
        issue_number=123,
        head_sha=_STALE_HEAD,
        attempts=3,
        max_retriggers=3,
        existing_pr_state={
            "escalation_reason": "stale_checks_retrigger_exhausted",
            "escalation_reasons_seen": ["stale_checks_retrigger_exhausted"],
        },
    )

    assert result is None
    assert app.gh.labels_added == []

    state = load_state(app.paths.state_file)
    assert _events(state, "stale_checks_retrigger_exhausted") == []
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "stale_checks_retrigger_exhausted"


def test_exhausted_escalation_does_not_refire_on_a_later_pass(tmp_path: Path) -> None:
    config = _stale_checks_config(stale_checks_max_retriggers=1)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithMissingRequiredAndRuns(runs=[])
    fake_gh.prs[0]["headRefOid"] = _STALE_HEAD
    fake_gh.prs[0]["updatedAt"] = _stale_updated_at()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "dispatched"}
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": [],
            "ci_run_never_created_head": _STALE_HEAD,
            "stale_checks_retrigger_attempts": 1,
            "stale_checks_last_retrigger_at": (
                (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            ),
        }
        save_state(app.paths.state_file, state)

    result1 = app.review(456)
    assert result1.data.get("stale_checks_retrigger_exhausted") is True
    state = load_state(app.paths.state_file)
    assert len(_events(state, "stale_checks_retrigger_exhausted")) == 1
    first_labels_added = list(app.gh.labels_added)

    result2 = app.review(456)
    assert result2.ok is True
    assert result2.data.get("pass_skipped") is True

    state = load_state(app.paths.state_file)
    assert len(_events(state, "stale_checks_retrigger_exhausted")) == 1
    assert app.gh.labels_added == first_labels_added
    assert state["issues"]["123"]["escalation_reason"] == "stale_checks_retrigger_exhausted"


def test_full_chain_detection_through_retrigger_to_exhaustion_escalation(
    tmp_path: Path,
) -> None:
    app = _app_with_conflict_and_missing_checks(
        tmp_path, stale_checks_grace_minutes=15, stale_checks_max_retriggers=2
    )

    result1 = app.review(456)
    assert result1.ok is False
    assert result1.data.get("stale_checks_retriggered") is True
    assert result1.data.get("stale_checks_retrigger_method") == "close_reopen"
    assert result1.data.get("stale_checks_retrigger_attempts") == 1

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["ci_run_never_created_head"] == _STALE_HEAD
    assert state["prs"]["456"]["is_missing_checks_only_block"] is True
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 1
    assert len(_events(state, "ci_run_never_created")) == 1
    assert len(_stale_checks_events(state)) == 1
    assert len(_events(state, "stale_checks_retrigger_exhausted")) == 0
    assert state["prs"]["456"]["status"] != "escalated"

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        backdated = (datetime.now(UTC) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        state["prs"]["456"]["stale_checks_last_retrigger_at"] = backdated
        save_state(app.paths.state_file, state)

    result2 = app.review(456)
    assert result2.data.get("stale_checks_retriggered") is True
    assert result2.data.get("stale_checks_retrigger_attempts") == 2

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 2
    assert len(_stale_checks_events(state)) == 2
    assert len(_events(state, "stale_checks_retrigger_exhausted")) == 0
    assert app.gh.pr_close_calls == [456, 456]
    assert app.gh.pr_reopen_calls == [456, 456]

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        backdated2 = (datetime.now(UTC) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        state["prs"]["456"]["stale_checks_last_retrigger_at"] = backdated2
        save_state(app.paths.state_file, state)

    result3 = app.review(456)
    assert result3.ok is False
    assert result3.data.get("stale_checks_retrigger_exhausted") is True
    assert result3.data.get("label_error") is None

    assert app.gh.pr_close_calls == [456, 456]
    assert app.gh.pr_reopen_calls == [456, 456]
    assert app.gh.push_empty_commit_calls == []

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["stale_checks_retrigger_attempts"] == 2
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "stale_checks_retrigger_exhausted"
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert state["prs"]["456"]["status"] == "escalated"
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added

    assert len(_events(state, "ci_run_never_created")) == 1
    assert len(_stale_checks_events(state)) == 2
    assert len(_events(state, "stale_checks_retrigger_exhausted")) == 1

    result4 = app.review(456)
    assert result4.data.get("stale_checks_retrigger_exhausted") is not True
    state = load_state(app.paths.state_file)
    assert app.gh.pr_close_calls == [456, 456]
    assert app.gh.pr_reopen_calls == [456, 456]
    assert app.gh.push_empty_commit_calls == []
    assert len(_events(state, "stale_checks_retrigger_exhausted")) == 1
    assert len(_stale_checks_events(state)) == 2
