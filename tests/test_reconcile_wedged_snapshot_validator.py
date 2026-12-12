"""Snapshot-backed branch-issue validation for mergequeue-wedged detection (issue #3559)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from _reconcile_fixtures import (
    _AVIATOR_FAILURE_OUTPUT,
    FakeGitHub,
    _aviator_check_run,
    _issue,
    _passing_check_run,
    _pr,
)

from charlie_work.config import OrchestratorConfig
from charlie_work.reconcile import detect_mergequeue_wedged, gather_drift_snapshot
from charlie_work.state import empty_state


def _wedged_config() -> OrchestratorConfig:
    base = OrchestratorConfig()
    return replace(
        base,
        auto_merge=replace(
            base.auto_merge,
            mergequeue_label="mergequeue",
            mergequeue_wedge_hours=24.0,
        ),
    )


def _wedged_fixture(issues: list[dict[str, Any]]) -> tuple[OrchestratorConfig, FakeGitHub]:
    config = _wedged_config()
    pr = {
        **_pr(1660, "OPEN", head_ref="agent/issue-709-stale"),
        "headRefOid": "sha-1660",
        "labels": [{"name": "mergequeue"}, {"name": "blocked"}],
    }
    gh = FakeGitHub(prs=[pr], issues=issues)
    failing_tests_run = _passing_check_run("Tests passed", run_id=2)
    failing_tests_run["conclusion"] = "failure"
    gh.check_runs_by_sha["sha-1660"] = [
        _aviator_check_run("failure", _AVIATOR_FAILURE_OUTPUT, run_id=1),
        failing_tests_run,
    ]
    return config, gh


def _closed_709_issues() -> list[dict[str, Any]]:
    return [_issue(709, [], state="CLOSED"), _issue(1234, [])]


def _assert_one_wedged_item(drift: list[Any]) -> Any:
    assert len(drift) == 1
    item = drift[0]
    assert item.kind == "mergequeue_wedged"
    assert item.pr_number == 1660
    return item


def test_wedged_rejects_binding_to_closed_issue_without_issue_list_method() -> None:
    config, gh = _wedged_fixture(_closed_709_issues())

    drift = detect_mergequeue_wedged(gh, config, empty_state())

    item = _assert_one_wedged_item(drift)
    assert item.issue_number is None
    assert item.add_labels == ()


def test_wedged_rejects_binding_to_closed_issue_given_a_snapshot() -> None:
    config, gh = _wedged_fixture(_closed_709_issues())
    snapshot = gather_drift_snapshot(gh, config)

    drift = detect_mergequeue_wedged(gh, config, empty_state(), snapshot=snapshot)

    item = _assert_one_wedged_item(drift)
    assert item.issue_number is None
    assert item.add_labels == ()


def test_wedged_given_a_snapshot_makes_no_issue_read() -> None:
    class RecordingIssueListFakeGitHub(FakeGitHub):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.issue_list_calls: list[dict[str, Any]] = []

        def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]:
            self.issue_list_calls.append({"labels": labels, "state": state})
            issues = self._issues
            if state is not None and state.upper() != "ALL":
                wanted = state.upper()
                issues = [i for i in issues if (i.get("state") or "OPEN").upper() == wanted]
            return issues

    config = _wedged_config()
    pr = {
        **_pr(1660, "OPEN", head_ref="agent/issue-709-stale"),
        "headRefOid": "sha-1660",
        "labels": [{"name": "mergequeue"}, {"name": "blocked"}],
    }
    gh = RecordingIssueListFakeGitHub(prs=[pr], issues=[_issue(709, [])])
    failing_tests_run = _passing_check_run("Tests passed", run_id=2)
    failing_tests_run["conclusion"] = "failure"
    gh.check_runs_by_sha["sha-1660"] = [
        _aviator_check_run("failure", _AVIATOR_FAILURE_OUTPUT, run_id=1),
        failing_tests_run,
    ]
    snapshot = gather_drift_snapshot(gh, config)
    gh.run_calls.clear()
    gh.issue_list_calls.clear()

    drift = detect_mergequeue_wedged(gh, config, empty_state(), snapshot=snapshot)

    _assert_one_wedged_item(drift)
    assert gh.issue_list_calls == []
    assert [call for call in gh.run_calls if len(call) > 1 and "issues" in call[1]] == []


def test_wedged_accepts_binding_to_open_issue() -> None:
    config, gh = _wedged_fixture([_issue(709, [])])

    drift = detect_mergequeue_wedged(gh, config, empty_state())

    item = _assert_one_wedged_item(drift)
    assert item.issue_number == 709
    assert item.add_labels == (config.labels.human_needed,)
