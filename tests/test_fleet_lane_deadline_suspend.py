from __future__ import annotations

import datetime
import sys
from pathlib import Path
from typing import Any

import pytest
from _deadline_fixtures import (
    _assert_merge_finalized,
    _build_app,
    _DeadlineAwareGitHub,
    _dispatch_pending_claim,
    _merge_ready_app,
    _ok_dispatch_sessions,
)
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    RunnersConfig,
    WorkerRoleConfig,
)
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.instrumentation import query_events
from charlie_work.pass_deadline import (
    PassDeadlineExceeded,
    pass_deadline_spent,
    set_pass_deadline_exceeded,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.workflow import OrchestratorApp


def test_loop_impl_epilogue_runs_cold_issue_list_after_spent_deadline(
    tmp_path: Path,
) -> None:
    fake_gh = _DeadlineAwareGitHub()
    app, paths, fake_gh = _build_app(tmp_path / "repo", gh=fake_gh)
    state = load_state(paths.state_file)
    state["issues"]["99"] = {"number": 99, "status": "escalated"}
    save_state(paths.state_file, state)

    set_pass_deadline_exceeded(fake_gh, lambda: True)

    result = app.loop(0, merge=False, deadline_exceeded=lambda: True)

    assert result.ok is True
    assert result.data["deadline_deferred"] is True
    assert "issue_list" in fake_gh.gh_calls
    assert fake_gh.deadline_refusals == []
    assert pass_deadline_spent(fake_gh) is False, "hook must be disarmed after the pass"
    completed = query_events(paths.state_file, kind="loop_completed")
    assert len(completed) == 1


def test_merge_ready_transition_runs_despite_deadline_spent_at_merge(
    tmp_path: Path,
) -> None:
    app, paths, fake_gh = _merge_ready_app(tmp_path)
    set_pass_deadline_exceeded(fake_gh, lambda: bool(fake_gh.merged))

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    _assert_merge_finalized(app, paths, fake_gh)
    assert pass_deadline_spent(fake_gh) is True, "suspend must re-arm the hook on exit"


def test_merge_ready_close_issue_runs_despite_deadline_spent_at_transition(
    tmp_path: Path,
) -> None:
    app, paths, fake_gh = _merge_ready_app(tmp_path)
    set_pass_deadline_exceeded(
        fake_gh,
        lambda: any(label == app.config.labels.done for _, label in fake_gh.labels_added),
    )

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    _assert_merge_finalized(app, paths, fake_gh)


def test_merge_ready_delete_branch_runs_despite_deadline_spent_at_close(
    tmp_path: Path,
) -> None:
    app, paths, fake_gh = _merge_ready_app(tmp_path)
    set_pass_deadline_exceeded(fake_gh, lambda: bool(fake_gh.closed_issues))

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    _assert_merge_finalized(app, paths, fake_gh)


def test_merge_ready_post_merge_tail_runs_despite_deadline_spent(
    tmp_path: Path,
) -> None:
    app, paths, fake_gh = _merge_ready_app(
        tmp_path,
        update_branch_strategy="front_of_train",
        runners=RunnersConfig(
            enabled=True,
            cancel_superseded_main_runs=True,
            workflow_name="CI",
        ),
    )
    fake_gh.issues.append(
        {
            "number": 789,
            "title": "Another fix",
            "url": "https://example.test/issues/789",
            "labels": [{"name": "automated-ready"}],
            "state": "OPEN",
        }
    )
    fake_gh.prs = [
        *fake_gh.prs,
        {
            "number": 789,
            "title": "Fix #789: other",
            "url": "https://example.test/pull/789",
            "headRefName": "agent/issue-789-another-fix",
            "baseRefName": "main",
            "headRefOid": "sha-def456",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #789\n\nTests: covered.",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    assert app.record_review(
        789, "approved", summary="lgtm", verdict_provenance="fresh_llm_review"
    ).ok
    set_pass_deadline_exceeded(fake_gh, lambda: bool(fake_gh.merged))

    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    _assert_merge_finalized(app, paths, fake_gh)
    assert fake_gh.deadline_refusals == []
    assert fake_gh.pr_update_branch_calls == [789]
    assert result.data["update_open_prs_results"][0]["pr_number"] == 789
    assert result.data["update_open_prs_results"][0]["updated"] is True
    assert result.data["cancel_superseded_runs_results"]["total_queued"] == 0
    assert pass_deadline_spent(fake_gh) is True, "suspend must re-arm the hook on exit"
    assert len(query_events(paths.state_file, kind="merge_succeeded")) == 1
    assert len(query_events(paths.state_file, kind="merge_ready")) == 1
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["consecutive_failed_merge_attempts"] == 0
    assert state["issues"]["123"]["status"] == "closed"
    assert "escalation_reason" not in state["issues"]["123"]
    assert state["prs"]["456"].get("status") == "merged"
    alarm_events = [e for e in state["events"] if e["kind"] == "merge_failed_attempt_alarm"]
    assert alarm_events == []


def test_merge_ready_mergequeue_handoff_refusal_propagates_cleanly(
    tmp_path: Path,
) -> None:
    app, paths, fake_gh = _merge_ready_app(
        tmp_path,
        mergequeue_label="mergequeue",
        mergequeue_skip_line_label=None,
        honor_human_block=False,
    )
    spent = {"hit": False}
    real_issue_view = fake_gh.issue_view
    fake_gh.issue_list = lambda *a, **k: []  # type: ignore[method-assign]

    def _issue_view_then_spend(number: int) -> Any:
        result = real_issue_view(number)
        spent["hit"] = True
        return result

    fake_gh.issue_view = _issue_view_then_spend  # type: ignore[method-assign]
    set_pass_deadline_exceeded(fake_gh, lambda: spent["hit"])

    with pytest.raises(PassDeadlineExceeded):
        app.merge_ready(456, merge=True)

    assert fake_gh.deadline_refusals == ["add_pr_label"]
    assert fake_gh.pr_labels_added == [], "the refused handoff must not appear applied"
    assert fake_gh.merged == []
    state = load_state(paths.state_file)
    pr_state = state["prs"].get("456", {})
    assert pr_state.get("consecutive_failed_merge_attempts", 0) == 0
    assert pr_state.get("merge_attempt_alarm", False) is False
    assert pr_state.get("status") != "mergequeue"
    alarm_events = [e for e in state["events"] if e["kind"] == "merge_failed_attempt_alarm"]
    assert alarm_events == []


def test_merge_ready_skip_line_read_refusal_propagates_cleanly(tmp_path: Path) -> None:
    app, paths, fake_gh = _merge_ready_app(
        tmp_path, mergequeue_label="mergequeue", honor_human_block=False
    )
    fake_gh.issues[0]["labels"] = [{"name": "automated-ready"}, {"name": "priority:critical"}]
    spent = {"hit": False}
    real_issue_view = fake_gh.issue_view
    fake_gh.issue_list = lambda *a, **k: []  # type: ignore[method-assign]

    def _issue_view_then_spend(number: int) -> Any:
        result = real_issue_view(number)
        spent["hit"] = True
        return result

    fake_gh.issue_view = _issue_view_then_spend  # type: ignore[method-assign]
    set_pass_deadline_exceeded(fake_gh, lambda: spent["hit"])

    with pytest.raises(PassDeadlineExceeded):
        app.merge_ready(456, merge=True)

    assert fake_gh.deadline_refusals == ["issue_view"]
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []
    pr_state = load_state(paths.state_file)["prs"].get("456", {})
    assert pr_state.get("status") != "mergequeue"


def test_merge_ready_human_block_read_refusal_propagates_cleanly(tmp_path: Path) -> None:
    app, paths, fake_gh = _merge_ready_app(
        tmp_path, mergequeue_label="mergequeue", mergequeue_skip_line_label=None
    )
    spent = {"hit": False}
    real_issue_view = fake_gh.issue_view
    fake_gh.issue_list = lambda *a, **k: []  # type: ignore[method-assign]

    def _issue_view_then_spend(number: int) -> Any:
        result = real_issue_view(number)
        spent["hit"] = True
        return result

    fake_gh.issue_view = _issue_view_then_spend  # type: ignore[method-assign]
    set_pass_deadline_exceeded(fake_gh, lambda: spent["hit"])

    with pytest.raises(PassDeadlineExceeded):
        app.merge_ready(456, merge=True)

    assert fake_gh.deadline_refusals == ["pr_discussion"]
    assert fake_gh.pr_labels_added == []
    assert fake_gh.merged == []
    state = load_state(paths.state_file)
    pr_state = state["prs"].get("456", {})
    assert pr_state.get("status") != "mergequeue"
    assert pr_state.get("consecutive_failed_merge_attempts", 0) == 0
    assert [e for e in state["events"] if e["kind"] == "merge_ready"] == []


def test_dispatch_refusal_between_claim_and_launch_leaves_recoverable_claim(
    tmp_path: Path, fake_host
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(0)")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    save_state(paths.state_file, empty_state())
    fake_gh = _DeadlineAwareGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    dispatch_calls: list[list[Any]] = []

    def _spy_dispatch_sessions(*args: Any, **kwargs: Any) -> list[Any]:
        requests = list(args[-1])
        dispatch_calls.append(requests)
        return _ok_dispatch_sessions(requests)

    fake_host(worker_launch=FakeWorkerLauncher([_spy_dispatch_sessions]))

    set_pass_deadline_exceeded(fake_gh, lambda: _dispatch_pending_claim(paths))

    with pytest.raises(PassDeadlineExceeded):
        app.dispatch(limit=1)

    assert fake_gh.deadline_refusals, "a post-claim gh call must be the refusal site"
    assert dispatch_calls == [], "dispatch_sessions must never run"
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["status"] == "dispatch_pending"
    assert entry["dispatch_pending_at"]

    entry["dispatch_pending_at"] = (
        datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=31)
    ).isoformat()
    save_state(paths.state_file, state)
    set_pass_deadline_exceeded(fake_gh, None)

    app.dispatch(limit=1)

    assert len(dispatch_calls) == 1, "worker launch must run on the retry"
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"
    assert (123, config.labels.in_progress) in fake_gh.labels_added


def test_dispatch_rework_refusal_between_claim_and_launch_leaves_recoverable_claim(
    tmp_path: Path, fake_host
) -> None:
    from charlie_work.reconcile import detect_drift

    config = OrchestratorConfig(
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; sys.exit(0)")),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    state = empty_state()
    state["issues"]["123"] = {
        "number": 123,
        "title": "Fix search",
        "url": "https://example.test/issues/123",
        "status": "rework_requested",
    }
    save_state(paths.state_file, state)

    fake_gh = _DeadlineAwareGitHub()
    fake_gh.issues[0]["labels"] = [{"name": config.labels.needs_rework}]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    dispatch_calls: list[list[Any]] = []

    def _spy_dispatch_sessions(*args: Any, **kwargs: Any) -> list[Any]:
        requests = list(args[-1])
        dispatch_calls.append(requests)
        return _ok_dispatch_sessions(requests)

    fake_host(worker_launch=FakeWorkerLauncher([_spy_dispatch_sessions]))

    set_pass_deadline_exceeded(fake_gh, lambda: _dispatch_pending_claim(paths))

    with pytest.raises(PassDeadlineExceeded):
        app.dispatch_rework()

    assert fake_gh.deadline_refusals, "a post-claim gh call must be the refusal site"
    assert dispatch_calls == [], "dispatch_sessions must never run"
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry["status"] == "dispatch_pending"
    assert entry["dispatch_pending_at"]

    set_pass_deadline_exceeded(fake_gh, None)
    result = app.dispatch_rework()
    assert result.data["selected_count"] == 0
    assert dispatch_calls == []

    state = load_state(paths.state_file)
    state["issues"]["123"]["dispatch_pending_at"] = (
        datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=31)
    ).isoformat()
    save_state(paths.state_file, state)
    drift = detect_drift(fake_gh, state, config)
    assert any(d.kind == "stale_dispatch_pending_claim" and d.issue_number == 123 for d in drift)
