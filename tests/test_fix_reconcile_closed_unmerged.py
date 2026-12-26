from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from charlie_work.config import OrchestratorConfig
from charlie_work.reconcile import apply_fixes, detect_drift
from charlie_work.state import empty_state

from _reconcile_fixtures import FakeGitHub, _issue, _pr


def test_closed_unmerged_pr_with_janitor_blocked_status_converges_to_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(528, "CLOSED", head_ref="agent/issue-100-x")],
        issues=[_issue(100, [])],
    )
    state = empty_state()
    state["prs"]["528"] = {"number": 528, "issue_number": 100, "status": "janitor_blocked"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1
    assert drift[0].pr_number == 528
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["528"]["status"] == "closed"
    assert new_state["prs"]["528"]["issue_number"] == 100


def test_closed_unmerged_pr_with_rework_requested_status_converges_to_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(500, "CLOSED", head_ref="agent/issue-495-x")],
        issues=[_issue(495, [])],
    )
    state = empty_state()
    state["prs"]["500"] = {"number": 500, "issue_number": 495, "status": "rework_requested"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["500"]["status"] == "closed"


def test_closed_unmerged_pr_with_reviewing_status_converges_to_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(700, "CLOSED", head_ref="agent/issue-200-x")],
        issues=[_issue(200, [])],
    )
    state = empty_state()
    state["prs"]["700"] = {"number": 700, "issue_number": 200, "status": "reviewing"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["700"]["status"] == "closed"


def test_closed_unmerged_pr_with_escalated_status_converges_to_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(800, "CLOSED", head_ref="agent/issue-300-x")],
        issues=[_issue(300, [])],
    )
    state = empty_state()
    state["prs"]["800"] = {"number": 800, "issue_number": 300, "status": "escalated"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["800"]["status"] == "closed"


def test_merged_pr_is_not_touched_by_closed_unmerged_state_converged() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(900, "MERGED", head_ref="agent/issue-400-x")],
        issues=[_issue(400, [config.labels.in_progress])],
    )
    state = empty_state()
    state["prs"]["900"] = {"number": 900, "issue_number": 400, "status": "reviewing"}

    drift = detect_drift(gh, state, config)
    assert [item for item in drift if item.kind == "closed_unmerged_pr_state_converged"] == []
    assert [item for item in drift if item.kind == "merged_outside_orchestrator"] != []


def test_closed_pr_already_closed_status_is_no_op_idempotent() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(548, "CLOSED", head_ref="agent/issue-500-x")],
        issues=[_issue(500, [])],
    )
    state = empty_state()
    state["prs"]["548"] = {"number": 548, "issue_number": 500, "status": "closed"}

    drift = detect_drift(gh, state, config)
    assert [item for item in drift if item.kind == "closed_unmerged_pr_state_converged"] == []


def test_closed_unmerged_pr_state_converged_preserves_other_fields() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(528, "CLOSED", head_ref="agent/issue-100-x")],
        issues=[_issue(100, [])],
    )
    state = empty_state()
    state["prs"]["528"] = {
        "number": 528,
        "issue_number": 100,
        "status": "janitor_blocked",
        "decision": "request_changes",
        "reviewed_head_sha": "abc123",
    }

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["528"]["status"] == "closed"
    assert new_state["prs"]["528"]["decision"] == "request_changes"
    assert new_state["prs"]["528"]["reviewed_head_sha"] == "abc123"


def test_closed_unmerged_pr_state_converged_fires_alongside_active_labels() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(528, "CLOSED", head_ref="agent/issue-100-x")],
        issues=[_issue(100, [config.labels.pr_open, config.labels.reviewing])],
    )
    state = empty_state()
    state["prs"]["528"] = {"number": 528, "issue_number": 100, "status": "janitor_blocked"}

    drift = detect_drift(gh, state, config)
    kinds = {item.kind for item in drift}
    assert "closed_unmerged_pr_active_labels" in kinds
    assert "closed_unmerged_pr_state_converged" in kinds


def test_closed_unmerged_pr_state_converged_second_pass_is_idempotent() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(528, "CLOSED", head_ref="agent/issue-100-x")],
        issues=[_issue(100, [])],
    )
    state = empty_state()
    state["prs"]["528"] = {"number": 528, "issue_number": 100, "status": "janitor_blocked"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["528"]["status"] == "closed"

    second_drift = [
        item
        for item in detect_drift(gh, new_state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert second_drift == []


def test_closed_unmerged_pr_issue_rework_requested_status_converges_to_dormant() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(500, "CLOSED", head_ref="agent/issue-495-x")],
        issues=[_issue(495, [config.labels.needs_rework])],
    )
    state = empty_state()
    state["issues"]["495"] = {"number": 495, "status": "rework_requested"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_issue_state_converged"
    ]
    assert len(drift) == 1
    assert drift[0].issue_number == 495
    assert drift[0].pr_number == 500
    assert drift[0].new_status is None

    new_state = apply_fixes(gh, state, drift, config)
    assert "status" not in new_state["issues"]["495"]
    assert new_state["issues"]["495"]["number"] == 495


@pytest.mark.parametrize("stuck_status", ["reviewing", "dispatched"])
def test_closed_unmerged_pr_issue_other_active_statuses_converge_to_dormant(
    stuck_status: str,
) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(700, "CLOSED", head_ref="agent/issue-200-x")],
        issues=[_issue(200, [])],
    )
    state = empty_state()
    state["issues"]["200"] = {"number": 200, "status": stuck_status}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_issue_state_converged"
    ]
    assert len(drift) == 1
    new_state = apply_fixes(gh, state, drift, config)
    assert "status" not in new_state["issues"]["200"]


def test_closed_unmerged_pr_issue_escalated_status_is_not_converged_to_dormant() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(948, "CLOSED", head_ref="agent/issue-894-x")],
        issues=[_issue(894, [config.labels.human_needed])],
    )
    state = empty_state()
    state["issues"]["894"] = {"number": 894, "status": "escalated"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_issue_state_converged"
    ]
    assert drift == []

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["894"]["status"] == "escalated"


def test_closed_unmerged_pr_issue_escalated_status_stable_across_passes() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(700, "CLOSED", head_ref="agent/issue-200-x")],
        issues=[_issue(200, [config.labels.human_needed])],
    )
    state = empty_state()
    state["issues"]["200"] = {"number": 200, "status": "escalated"}

    for _ in range(2):
        drift = [
            item
            for item in detect_drift(gh, state, config)
            if item.kind == "closed_unmerged_pr_issue_state_converged"
        ]
        assert drift == []
        state = apply_fixes(gh, state, drift, config)
        assert state["issues"]["200"]["status"] == "escalated"


def test_closed_unmerged_pr_issue_state_converged_skips_closed_github_issue() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(800, "CLOSED", head_ref="agent/issue-300-x")],
        issues=[_issue(300, [], state="CLOSED")],
    )
    state = empty_state()
    state["issues"]["300"] = {"number": 300, "status": "rework_requested"}

    drift = detect_drift(gh, state, config)
    assert [
        item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"
    ] == []
    assert [item for item in drift if item.kind == "state_active_status_issue_closed"] != []


def test_closed_unmerged_pr_issue_state_converged_idempotent() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(500, "CLOSED", head_ref="agent/issue-495-x")],
        issues=[_issue(495, [])],
    )
    state = empty_state()
    state["issues"]["495"] = {"number": 495, "status": "rework_requested"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_issue_state_converged"
    ]
    new_state = apply_fixes(gh, state, drift, config)
    assert "status" not in new_state["issues"]["495"]

    second_drift = [
        item
        for item in detect_drift(gh, new_state, config)
        if item.kind == "closed_unmerged_pr_issue_state_converged"
    ]
    assert second_drift == []


def test_closed_unmerged_pr_issue_state_converged_fires_alongside_active_labels() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(528, "CLOSED", head_ref="agent/issue-100-x")],
        issues=[_issue(100, [config.labels.pr_open, config.labels.reviewing])],
    )
    state = empty_state()
    state["prs"]["528"] = {"number": 528, "issue_number": 100, "status": "janitor_blocked"}
    state["issues"]["100"] = {"number": 100, "status": "reviewing"}

    kinds = {item.kind for item in detect_drift(gh, state, config)}
    assert "closed_unmerged_pr_active_labels" in kinds
    assert "closed_unmerged_pr_state_converged" in kinds
    assert "closed_unmerged_pr_issue_state_converged" in kinds


def test_closed_unmerged_pr_issue_state_converged_preserves_other_fields() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(500, "CLOSED", head_ref="agent/issue-495-x")],
        issues=[_issue(495, [])],
    )
    state = empty_state()
    state["issues"]["495"] = {
        "number": 495,
        "status": "rework_requested",
        "title": "cached title",
        "url": "https://example.test/issues/495",
    }

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_issue_state_converged"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)
    assert "status" not in new_state["issues"]["495"]
    assert new_state["issues"]["495"]["title"] == "cached title"
    assert new_state["issues"]["495"]["url"] == "https://example.test/issues/495"


def test_open_issue_with_open_pr_and_rework_requested_is_not_converged() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(456, "OPEN", head_ref="agent/issue-123-x")],
        issues=[_issue(123, [config.labels.needs_rework])],
    )
    state = empty_state()
    state["issues"]["123"] = {"number": 123, "status": "rework_requested"}

    drift = detect_drift(gh, state, config)
    assert [
        item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"
    ] == []


def test_closed_unmerged_tracked_pr_with_none_status_converges_to_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(529, "CLOSED", head_ref="agent/issue-110-x")],
        issues=[_issue(110, [])],
    )
    state = empty_state()
    state["prs"]["529"] = {"number": 529, "issue_number": 110}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["529"]["status"] == "closed"
    assert new_state["prs"]["529"]["issue_number"] == 110


def test_closed_unmerged_untracked_pr_is_not_invented() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(999, "CLOSED", head_ref="agent/issue-120-x")],
        issues=[_issue(120, [])],
    )
    state = empty_state()

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert drift == []


def test_closed_unmerged_pr_rules_skip_issue_when_dispatch_postdates_close() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    dispatched_at = (now - timedelta(minutes=22)).isoformat().replace("+00:00", "Z")
    assert dispatched_at > closed_at

    gh = FakeGitHub(
        prs=[_pr(1214, "CLOSED", head_ref="agent/issue-1068-x", closed_at=closed_at)],
        issues=[_issue(1068, [config.labels.in_progress])],
    )
    state = empty_state()
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "dispatched",
        "dispatched_at": dispatched_at,
        "worker_pid": 29512,
    }

    drift = detect_drift(gh, state, config)
    assert [item for item in drift if item.kind == "closed_unmerged_pr_active_labels"] == []
    assert [
        item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"
    ] == []

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["1068"]["status"] == "dispatched"
    assert new_state["issues"]["1068"]["dispatched_at"] == dispatched_at
    assert (1068, config.labels.in_progress) not in gh.labels_removed


def test_closed_unmerged_pr_state_converged_still_fires_for_stale_pr_entry() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    dispatched_at = (now - timedelta(minutes=22)).isoformat().replace("+00:00", "Z")

    gh = FakeGitHub(
        prs=[_pr(1214, "CLOSED", head_ref="agent/issue-1068-x", closed_at=closed_at)],
        issues=[_issue(1068, [config.labels.in_progress])],
    )
    state = empty_state()
    state["prs"]["1214"] = {"number": 1214, "issue_number": 1068, "status": "reviewing"}
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "dispatched",
        "dispatched_at": dispatched_at,
    }

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "closed_unmerged_pr_state_converged"
    ]
    assert len(drift) == 1
    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["1214"]["status"] == "closed"


def test_closed_unmerged_pr_rules_skip_issue_when_pr_number_points_elsewhere() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    gh = FakeGitHub(
        prs=[
            _pr(1348, "CLOSED", head_ref="agent/issue-1342-x", closed_at=closed_at),
            _pr(1399, "OPEN", head_ref="agent/issue-1342-y"),
        ],
        issues=[_issue(1342, [config.labels.in_progress])],
    )
    state = empty_state()
    state["issues"]["1342"] = {
        "number": 1342,
        "status": "reviewing",
        "pr_number": 1399,
    }

    drift = detect_drift(gh, state, config)
    assert [item for item in drift if item.kind == "closed_unmerged_pr_active_labels"] == []
    assert [
        item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"
    ] == []


def test_closed_unmerged_pr_rules_fire_when_pr_number_is_stale_dangling() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    gh = FakeGitHub(
        prs=[_pr(1348, "CLOSED", head_ref="agent/issue-1342-x", closed_at=closed_at)],
        issues=[_issue(1342, [config.labels.in_progress])],
    )
    state = empty_state()
    state["issues"]["1342"] = {
        "number": 1342,
        "status": "reviewing",
        "pr_number": 1399,
    }

    drift = detect_drift(gh, state, config)
    assert len([item for item in drift if item.kind == "closed_unmerged_pr_active_labels"]) == 1
    assert (
        len([item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"])
        == 1
    )


def test_closed_unmerged_pr_rules_fire_when_session_predates_close() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    dispatched_at = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    closed_at = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert dispatched_at < closed_at

    gh = FakeGitHub(
        prs=[_pr(500, "CLOSED", head_ref="agent/issue-495-x", closed_at=closed_at)],
        issues=[_issue(495, [config.labels.in_progress])],
    )
    state = empty_state()
    state["issues"]["495"] = {
        "number": 495,
        "status": "dispatched",
        "dispatched_at": dispatched_at,
    }

    drift = detect_drift(gh, state, config)
    assert len([item for item in drift if item.kind == "closed_unmerged_pr_active_labels"]) == 1
    assert (
        len([item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"])
        == 1
    )


def test_closed_unmerged_pr_rules_fire_when_no_session_timestamp() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    gh = FakeGitHub(
        prs=[_pr(500, "CLOSED", head_ref="agent/issue-495-x", closed_at=closed_at)],
        issues=[_issue(495, [config.labels.needs_rework])],
    )
    state = empty_state()
    state["issues"]["495"] = {"number": 495, "status": "rework_requested"}

    drift = detect_drift(gh, state, config)
    assert len([item for item in drift if item.kind == "closed_unmerged_pr_active_labels"]) == 1
    assert (
        len([item for item in drift if item.kind == "closed_unmerged_pr_issue_state_converged"])
        == 1
    )
