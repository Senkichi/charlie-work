from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from charlie_work.ci_absence import runs_terminally_without_jobs
from charlie_work.state import load_state, save_state

from _stale_checks_fixtures import _app_with_conflict_and_missing_checks, _events

_REJECTED_RUN: dict[str, Any] = {"status": "completed", "conclusion": "failure", "jobs": []}


def test_completed_run_with_no_jobs_routes_to_rework(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, runs=[_REJECTED_RUN])

    result = app.review(456)

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] != "janitor_blocked"
    assert state["issues"]["123"]["status"] == "rework_requested"
    events = _events(state, "workflow_no_jobs")
    assert len(events) == 1
    assert events[0]["payload"]["head_sha"] == app.gh.prs[0]["headRefOid"]
    assert events[0]["payload"]["missing_checks"]
    assert result.data["decision"] == "request_changes"
    written = "".join(
        f.read_text(encoding="utf-8", errors="ignore") for f in tmp_path.rglob("*") if f.is_file()
    )
    assert "workflow file invalid: run completed with no jobs" in written
    assert app.gh.pr_close_calls == []


def test_in_progress_run_without_jobs_stays_pending(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(
        tmp_path, runs=[{"status": "in_progress", "conclusion": None, "jobs": []}]
    )

    result = app.review(456)

    state = load_state(app.paths.state_file)
    assert result.ok is False
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["issues"]["123"]["status"] == "dispatched"
    assert _events(state, "workflow_no_jobs") == []


def test_no_jobs_event_deduped_per_head_but_route_repeats(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, runs=[_REJECTED_RUN])

    app.review(456)
    app.review(456)

    state = load_state(app.paths.state_file)
    assert len(_events(state, "workflow_no_jobs")) == 1
    assert state["prs"]["456"]["workflow_no_jobs_head"] == app.gh.prs[0]["headRefOid"]


def test_never_created_then_no_jobs_on_same_head_routes_to_rework(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, runs=[])

    app.review(456)

    state = load_state(app.paths.state_file)
    head = app.gh.prs[0]["headRefOid"]
    assert state["prs"]["456"]["ci_run_never_created_head"] == head
    assert _events(state, "workflow_no_jobs") == []
    assert state["issues"]["123"]["status"] != "rework_requested"

    app.gh._runs = [_REJECTED_RUN]
    state["prs"]["456"]["stale_checks_retrigger_attempts"] = 1
    save_state(app.paths.state_file, state)

    app.review(456)

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert len(_events(state, "workflow_no_jobs")) == 1
    assert state["prs"]["456"]["workflow_no_jobs_head"] == head


def test_no_jobs_head_keeps_routing_to_rework_on_later_same_head_passes(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, runs=[])
    app.review(456)
    state = load_state(app.paths.state_file)
    head = app.gh.prs[0]["headRefOid"]
    assert state["prs"]["456"]["ci_run_never_created_head"] == head

    app.gh._runs = [_REJECTED_RUN]
    state["prs"]["456"]["stale_checks_retrigger_attempts"] = 1
    save_state(app.paths.state_file, state)
    app.review(456)
    assert load_state(app.paths.state_file)["issues"]["123"]["status"] == "rework_requested"

    for attempts in (1, 2):
        state = load_state(app.paths.state_file)
        state["issues"]["123"]["status"] = "dispatched"
        state["prs"]["456"]["stale_checks_retrigger_attempts"] = attempts
        save_state(app.paths.state_file, state)
        closes_before = len(app.gh.pr_close_calls)

        app.review(456)

        state = load_state(app.paths.state_file)
        assert state["issues"]["123"]["status"] == "rework_requested"
        assert state["prs"]["456"]["status"] != "janitor_blocked"
        assert len(app.gh.pr_close_calls) == closes_before
    assert len(_events(state, "workflow_no_jobs")) == 1


def test_known_never_created_head_not_requeried_within_same_attempt(tmp_path: Path) -> None:
    app = _app_with_conflict_and_missing_checks(tmp_path, runs=[])
    app.review(456)
    app.review(456)
    calls: list[str] = []
    real = app.gh.workflow_runs_for_head
    app.gh.workflow_runs_for_head = lambda sha: (calls.append(sha), real(sha))[1]  # type: ignore[method-assign]

    app.review(456)

    assert calls == []


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], False),
        ([_REJECTED_RUN], True),
        ([{"status": "completed", "conclusion": "failure"}], True),
        ([{"status": "completed", "conclusion": "startup_failure"}], True),
        ([{"status": "completed", "conclusion": "success"}], False),
        ([{"status": "completed", "conclusion": "failure", "jobs": [{"id": 1}]}], False),
        ([_REJECTED_RUN, {"status": "queued", "conclusion": None}], False),
    ],
)
def test_runs_terminally_without_jobs(runs: list[dict[str, Any]], expected: bool) -> None:
    assert runs_terminally_without_jobs(runs) is expected
