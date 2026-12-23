from __future__ import annotations

import json
import logging
import pytest
from _reconcile_fixtures import (
    FakeGitHub,
    _EmptyStdoutGitHub,
    _issue,
    _pr,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.github import (
    GitHubError,
    GraphQLBudgetError,
)
from charlie_work.reconcile import (
    detect_drift,
    _LIST_LIMIT as reconcile_list_limit,
)
from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    empty_state,
)


def test_detect_drift_issue_snapshot_paginated_finalizes_in_window_and_skips_missing(
    caplog,
) -> None:
    caplog.set_level(logging.WARNING)
    config = OrchestratorConfig()
    closed_issue_number = reconcile_list_limit
    issues = [_issue(i, [config.labels.ready]) for i in range(1, reconcile_list_limit)]
    issues.append(_issue(closed_issue_number, [config.labels.in_progress], state="CLOSED"))
    gh = FakeGitHub(prs=[], issues=issues)
    state = empty_state()
    state["issues"][str(closed_issue_number)] = {
        "number": closed_issue_number,
        "status": "dispatched",
    }
    out_of_window_issue_number = reconcile_list_limit + 1000
    state["issues"][str(out_of_window_issue_number)] = {
        "number": out_of_window_issue_number,
        "status": "dispatched",
    }

    drift = detect_drift(gh, state, config)

    closed_items = [item for item in drift if item.kind == "state_active_status_issue_closed"]
    assert len(closed_items) == 1
    assert closed_items[0].issue_number == closed_issue_number
    assert [item for item in drift if item.kind == "issue_status_normalized"] == []
    assert not any(item.kind == "snapshot_truncated" for item in drift)
    assert "truncated" not in caplog.text.lower()


def test_detect_drift_issue_snapshot_paginated_skips_genuinely_missing_issue() -> None:
    config = OrchestratorConfig()
    out_of_window_issue_number = reconcile_list_limit + 1000
    issues = [_issue(i, [config.labels.ready]) for i in range(1, reconcile_list_limit + 1)]
    gh = FakeGitHub(prs=[], issues=issues)
    state = empty_state()
    state["issues"][str(out_of_window_issue_number)] = {
        "number": out_of_window_issue_number,
        "status": "dispatched",
    }

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "state_active_status_issue_closed"] == []
    assert [item for item in drift if item.kind == "issue_status_normalized"] == []
    assert not any(item.kind == "snapshot_truncated" for item in drift)


def test_detect_drift_snapshot_not_truncated_finalizes_closed_issues() -> None:
    config = OrchestratorConfig()
    closed_issue_number = reconcile_list_limit - 1
    issues = [_issue(i, [config.labels.ready]) for i in range(1, closed_issue_number)]
    issues.append(_issue(closed_issue_number, [config.labels.in_progress], state="CLOSED"))
    gh = FakeGitHub(prs=[], issues=issues)
    state = empty_state()
    state["issues"][str(closed_issue_number)] = {
        "number": closed_issue_number,
        "status": "dispatched",
    }

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "snapshot_truncated"] == []
    closed_items = [item for item in drift if item.kind == "state_active_status_issue_closed"]
    assert len(closed_items) == 1
    assert closed_items[0].issue_number == closed_issue_number


def test_detect_drift_issue_status_normalized_skips_under_incomplete_pr_snapshot() -> None:
    config = OrchestratorConfig()
    target_issue_number = 1
    tracked_pr_number = 999999
    issues = [_issue(target_issue_number, [])]
    prs = [
        _pr(i, "OPEN", head_ref=f"agent/issue-{i + 100000}-x")
        for i in range(1, reconcile_list_limit + 1)
    ]
    gh = FakeGitHub(prs=prs, issues=issues)
    state = empty_state()
    state["issues"][str(target_issue_number)] = {
        "number": target_issue_number,
        "status": "closed",
    }
    state["prs"][str(tracked_pr_number)] = {
        "number": tracked_pr_number,
        "issue_number": target_issue_number,
        "status": "reviewing",
    }

    drift = detect_drift(gh, state, config)

    bad = [
        item
        for item in drift
        if item.kind == "issue_status_normalized"
        and item.issue_number == target_issue_number
        and item.new_status is None
    ]
    assert bad == []

    deferred = [
        item
        for item in drift
        if item.kind == "snapshot_truncated" and "issue_status_normalized deferred" in item.detail
    ]
    assert len(deferred) == 1
    assert str(target_issue_number) in deferred[0].detail


def test_detect_drift_issue_status_normalized_none_still_fires_with_no_tracked_pr_anywhere() -> (
    None
):
    config = OrchestratorConfig()
    target_issue_number = 1
    issues = [_issue(target_issue_number, [])]
    prs = [
        _pr(i, "OPEN", head_ref=f"agent/issue-{i + 100000}-x")
        for i in range(1, reconcile_list_limit + 1)
    ]
    gh = FakeGitHub(prs=prs, issues=issues)
    state = empty_state()
    state["issues"][str(target_issue_number)] = {
        "number": target_issue_number,
        "status": "closed",
    }

    drift = detect_drift(gh, state, config)

    matches = [
        item
        for item in drift
        if item.kind == "issue_status_normalized"
        and item.issue_number == target_issue_number
        and item.new_status is None
    ]
    assert len(matches) == 1

    deferred = [
        item
        for item in drift
        if item.kind == "snapshot_truncated" and "issue_status_normalized deferred" in item.detail
    ]
    assert deferred == []


def test_detect_drift_issue_status_normalized_none_still_fires_when_pr_snapshot_complete() -> None:
    config = OrchestratorConfig()
    target_issue_number = 1
    issues = [_issue(target_issue_number, [])]
    prs = [_pr(2, "OPEN", head_ref="agent/issue-99999-x")]
    gh = FakeGitHub(prs=prs, issues=issues)
    state = empty_state()
    state["issues"][str(target_issue_number)] = {
        "number": target_issue_number,
        "status": "closed",
    }

    drift = detect_drift(gh, state, config)

    matches = [
        item
        for item in drift
        if item.kind == "issue_status_normalized"
        and item.issue_number == target_issue_number
        and item.new_status is None
    ]
    assert len(matches) == 1


def test_detect_drift_issue_status_normalized_closed_wins_despite_incomplete_pr_snapshot() -> None:
    config = OrchestratorConfig()
    target_issue_number = 1
    issues = [_issue(target_issue_number, [], state="CLOSED")]
    prs = [
        _pr(i, "OPEN", head_ref=f"agent/issue-{i + 100000}-x")
        for i in range(1, reconcile_list_limit + 1)
    ]
    gh = FakeGitHub(prs=prs, issues=issues)
    state = empty_state()
    state["issues"][str(target_issue_number)] = {
        "number": target_issue_number,
        "status": "garbage-value",
    }

    drift = detect_drift(gh, state, config)

    matches = [
        item
        for item in drift
        if item.kind == "issue_status_normalized" and item.issue_number == target_issue_number
    ]
    assert len(matches) == 1
    assert matches[0].new_status == "closed"


def test_detect_drift_issue_status_normalized_open_pr_wins_despite_incomplete_pr_snapshot() -> (
    None
):
    config = OrchestratorConfig()
    target_issue_number = 1
    issues = [_issue(target_issue_number, [config.labels.pr_open])]
    prs = [_pr(1, "OPEN", head_ref=f"agent/issue-{target_issue_number}-x")]
    prs += [
        _pr(i, "OPEN", head_ref=f"agent/issue-{i + 100000}-x")
        for i in range(2, reconcile_list_limit + 1)
    ]
    gh = FakeGitHub(prs=prs, issues=issues)
    state = empty_state()
    state["issues"][str(target_issue_number)] = {
        "number": target_issue_number,
        "status": "closed",
    }

    drift = detect_drift(gh, state, config)

    matches = [
        item
        for item in drift
        if item.kind == "issue_status_normalized" and item.issue_number == target_issue_number
    ]
    assert len(matches) == 1
    assert matches[0].new_status == PASSIVE_OPEN_STATUS


def test_detect_drift_fork_pr_branch_name_does_not_bind() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(
                1,
                "MERGED",
                head_ref="agent/issue-42-fix",
                is_cross_repository=True,
            )
        ],
        issues=[_issue(42, [config.labels.in_progress])],
    )
    state = empty_state()
    state["prs"]["1"] = {"status": "reviewing"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "merged_outside_orchestrator"]
    assert len(matches) == 1
    assert matches[0].issue_number is None
    assert matches[0].pr_number == 1


def test_detect_drift_fork_pr_closing_keyword_does_not_bind() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(
                1,
                "MERGED",
                head_ref="attacker-branch",
                body="Closes #42",
                is_cross_repository=True,
            )
        ],
        issues=[_issue(42, [config.labels.in_progress])],
    )
    state = empty_state()
    state["prs"]["1"] = {"status": "reviewing"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "merged_outside_orchestrator"]
    assert len(matches) == 1
    assert matches[0].issue_number is None
    assert matches[0].pr_number == 1


def test_detect_drift_defers_when_graphql_rate_limit_below_threshold() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress])],
        rate_limit_sufficient=False,
        rate_limit_remaining=100,
        rate_limit_reset=1234567890,
    )

    with pytest.raises(GraphQLBudgetError) as exc_info:
        detect_drift(gh, empty_state(), config)

    assert exc_info.value.remaining == 100
    assert exc_info.value.reset_at == 1234567890
    assert exc_info.value.threshold == config.runtime.graphql_rate_limit_threshold


def test_detect_drift_leaves_state_untouched_when_snapshot_unreadable() -> None:
    config = OrchestratorConfig()
    state = empty_state()
    state["prs"]["999"] = {
        "issue_number": 5,
        "status": "reviewing",
        "decision": "approved",
    }
    before = json.dumps(state, sort_keys=True)

    with pytest.raises(GitHubError):
        detect_drift(_EmptyStdoutGitHub(), state, config)  # type: ignore[arg-type]

    assert json.dumps(state, sort_keys=True) == before
    assert state["prs"]["999"]["decision"] == "approved"
