"""Golden pins for one composite Reconcile round.

These characterization tests pin the current four-detector round and the
cost of its repeated list reads so the reconcile-readonly series can change
the gathering shape without silently changing behavior.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from _reconcile_fixtures import (
    _AVIATOR_FAILURE_OUTPUT,
    FakeGitHub,
    _aviator_check_run,
    _issue,
    _passing_check_run,
    _pr,
)

import charlie_work.reconcile as reconcile_module
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import (
    apply_fixes,
    detect_aviator_stale_blocked,
    detect_drift,
    detect_mergequeue_not_approved,
    detect_mergequeue_wedged,
)
from charlie_work.state import empty_state, save_state
from charlie_work.workflow import OrchestratorApp


def _golden_config() -> OrchestratorConfig:
    return replace(
        OrchestratorConfig(),
        auto_merge=replace(
            OrchestratorConfig().auto_merge,
            mergequeue_label="mergequeue",
            queue_bot_login="aviator-app[bot]",
            mergequeue_wedge_hours=24.0,
        ),
    )


def _round_fixture() -> tuple[OrchestratorConfig, FakeGitHub, dict[str, Any]]:
    config = _golden_config()
    labels = config.labels
    mergequeue_label = config.auto_merge.mergequeue_label
    assert mergequeue_label is not None

    prs = [
        _pr(101, "MERGED", head_ref="agent/issue-11-x"),
        _pr(
            102,
            "CLOSED",
            head_ref="agent/issue-12-x",
            closed_at="2026-12-01T00:00:00Z",
        ),
        _pr(103, "OPEN", head_ref="agent/issue-13-x"),
        _pr(104, "OPEN", head_ref="feature/unowned"),
        {
            **_pr(105, "OPEN", head_ref="mq-bot-1"),
            "author": {"login": "aviator-app[bot]"},
        },
        {
            **_pr(106, "OPEN", head_ref="agent/issue-16-x"),
            "headRefOid": "sha-106",
            "labels": [{"name": "blocked"}],
        },
        {
            **_pr(107, "OPEN", head_ref="agent/issue-17-x"),
            "headRefOid": "sha-107",
            "labels": [{"name": mergequeue_label}],
        },
        {
            **_pr(108, "OPEN", head_ref="agent/issue-18-x"),
            "headRefOid": "sha-108",
            "labels": [{"name": mergequeue_label}, {"name": "blocked"}],
        },
        _pr(109, "OPEN", head_ref="agent/issue-14-x"),
        _pr(110, "OPEN", head_ref="feature/x", body="Closes " + "#" + "777"),
    ]
    issues = [
        _issue(11, [labels.in_progress]),
        _issue(12, [labels.pr_open]),
        _issue(13, [labels.in_progress]),
        _issue(14, [labels.pr_open]),
        _issue(16, [labels.pr_open]),
        _issue(17, [labels.pr_open]),
        _issue(18, [labels.pr_open]),
        _issue(21, [labels.in_progress]),
        _issue(22, [labels.done, labels.in_progress]),
        _issue(23, [labels.human_needed]),
        _issue(24, [labels.in_progress]),
        _issue(32, [labels.in_progress], state="CLOSED"),
        _issue(33, []),
    ]
    gh = FakeGitHub(
        prs=prs,
        issues=issues,
        fail_remove_labels={(21, labels.in_progress)},
    )
    gh.check_runs_by_sha["sha-106"] = [
        _aviator_check_run("failure", _AVIATOR_FAILURE_OUTPUT, run_id=1),
        _passing_check_run("Tests passed", run_id=2),
    ]
    wedged_tests_run = _passing_check_run("Tests passed", run_id=2)
    wedged_tests_run["conclusion"] = "failure"
    gh.check_runs_by_sha["sha-108"] = [
        _aviator_check_run("failure", _AVIATOR_FAILURE_OUTPUT, run_id=1),
        wedged_tests_run,
    ]

    state = empty_state()
    state["prs"] = {
        "101": {"issue_number": 11, "status": "pr_open"},
        "102": {"issue_number": 12, "status": "pr_open"},
        "103": {"issue_number": 13},
        "199": {"issue_number": 99, "status": "pr_open"},
    }
    state["issues"] = {
        "12": {"status": "dispatched", "pr_number": 102},
        "14": {"status": "pr_open", "pr_number": 999},
        "24": {"status": "escalated"},
        "31": {
            "status": "dispatch_pending",
            "dispatch_pending_at": "2020-01-01T00:00:00Z",
        },
        "32": {"status": "dispatched"},
        "33": {"status": "weird"},
    }
    return config, gh, state


def _detect_round(
    gh: FakeGitHub,
    state: dict[str, Any],
    config: OrchestratorConfig,
    repo_root: Path,
):
    return (
        detect_drift(gh, state, config, repo_root=repo_root)
        + detect_aviator_stale_blocked(gh, config, repo_root=repo_root, state=state)
        + detect_mergequeue_not_approved(gh, config, repo_root=repo_root)
        + detect_mergequeue_wedged(gh, config, state, repo_root=repo_root)
    )


def _expected_round_shape(config: OrchestratorConfig) -> list[tuple[Any, ...]]:
    labels = config.labels
    mergequeue_label = config.auto_merge.mergequeue_label
    return [
        ("merged_outside_orchestrator", 11, 101, (), (), None),
        ("closed_unmerged_pr_active_labels", 12, 102, (labels.pr_open,), (), None),
        ("closed_unmerged_pr_state_converged", 12, 102, (), (), "closed"),
        ("closed_unmerged_pr_issue_state_converged", 12, 102, (), (), None),
        ("pr_status_normalized", 13, 103, (), (), "open_passive"),
        ("pr_linked_issue_not_in_repo", 777, 110, (), (), None),
        ("state_pr_missing_on_github", 99, 199, (), (), None),
        (
            "issue_active_label_with_open_pr",
            13,
            103,
            (labels.in_progress,),
            (labels.pr_open,),
            "open_passive",
        ),
        ("stale_issue_pr_number", 14, 109, (), (), None),
        (
            "issue_active_label_no_open_pr",
            21,
            None,
            (labels.in_progress,),
            (labels.ready,),
            None,
        ),
        ("done_label_with_active_labels", 22, None, (labels.in_progress,), (), None),
        ("terminal_state_stale", 23, None, (), (), None),
        (
            "escalated_labels_converged",
            24,
            None,
            (labels.in_progress,),
            (labels.human_needed,),
            None,
        ),
        ("stale_dispatch_pending_claim", 31, None, (), (), None),
        ("state_active_status_issue_closed", 32, None, (labels.in_progress,), (), None),
        ("issue_status_normalized", 14, None, (), (), "open_passive"),
        ("issue_status_normalized", 33, None, (), (), None),
        ("aviator_stale_blocked", 16, 106, ("blocked",), (), None),
        ("mergequeue_revoked", 17, 107, (mergequeue_label,), (), None),
        ("mergequeue_revoked", 18, 108, (mergequeue_label,), (), None),
        (
            "mergequeue_wedged",
            18,
            108,
            (mergequeue_label,),
            (labels.human_needed,),
            None,
        ),
    ]


def test_round_golden_drift_order(tmp_path: Path) -> None:
    config, gh, state = _round_fixture()

    drift = _detect_round(gh, state, config, tmp_path)

    observed = [
        (
            item.kind,
            item.issue_number,
            item.pr_number,
            item.remove_labels,
            item.add_labels,
            item.new_status,
        )
        for item in drift
    ]
    assert observed == _expected_round_shape(config)
    assert all(item.pr_number not in {104, 105} for item in drift)
    assert gh.labels_added == []
    assert gh.labels_removed == []
    assert gh.pr_labels_removed == []


def _assert_iso8601_and_drop(entries: dict[str, Any], key: str, field: str) -> None:
    value = entries[key].pop(field)
    assert datetime.fromisoformat(str(value).replace("Z", "+00:00")) is not None


def _event_fix_actions(
    events: list[dict[str, Any]], kind: str, issue_number: int | None, pr_number: int | None
) -> list[str]:
    matches = [
        event["payload"]["fix_actions"]
        for event in events
        if event["payload"]["kind"] == kind
        and event["payload"]["issue_number"] == issue_number
        and event["payload"]["pr_number"] == pr_number
    ]
    assert len(matches) == 1
    return matches[0]


def test_round_golden_apply_fixes_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, gh, state = _round_fixture()
    labels = config.labels
    mergequeue_label = config.auto_merge.mergequeue_label
    assert mergequeue_label is not None
    drift = _detect_round(gh, state, config, tmp_path)
    input_state_before = copy.deepcopy(state)
    monkeypatch.setattr(
        "charlie_work.worker._alive_review_worker_issue_numbers",
        lambda _reviews_dir: {102},
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    new_state = apply_fixes(
        gh,
        state,
        drift,
        config,
        repo_root=tmp_path,
        state_path=paths.state_file,
    )

    reconcile_events = [event for event in new_state["events"] if event["kind"] == "reconcile"]
    event_shape = [
        (event["payload"]["kind"], event["payload"]["issue_number"], event["payload"]["pr_number"])
        for event in reconcile_events
    ]
    expected_shape = [
        (kind, issue_number, pr_number)
        for kind, issue_number, pr_number, _remove, _add, _status in _expected_round_shape(config)
    ]
    expected_shape.remove(("closed_unmerged_pr_active_labels", 12, 102))
    assert event_shape == expected_shape

    assert _event_fix_actions(reconcile_events, "issue_active_label_no_open_pr", 21, None) == [
        f"remove label '{labels.in_progress}' from issue #21",
        f"add label '{labels.ready}' to issue #21",
        "label_write_failed: true",
    ]
    assert _event_fix_actions(reconcile_events, "pr_linked_issue_not_in_repo", 777, 110) == [
        "surface cross-repo linkage failure for PR #110 (closing ref issue #777 not in this repo)"
    ]
    assert _event_fix_actions(reconcile_events, "mergequeue_wedged", 18, 108) == [
        f"remove label '{mergequeue_label}' from PR #108",
        f"escalate issue #18 to '{labels.human_needed}'",
    ]

    assert gh.labels_added == [
        (11, labels.done),
        (13, labels.pr_open),
        (21, labels.ready),
        (24, labels.human_needed),
        (18, labels.human_needed),
    ]
    assert gh.labels_removed == [
        (11, labels.human_needed),
        (11, labels.in_progress),
        (11, labels.merge_hold),
        (11, labels.needs_rework),
        (11, labels.operator_queue),
        (11, labels.pr_open),
        (11, labels.queued),
        (11, labels.review_ready),
        (11, labels.reviewing),
        (11, labels.ready),
        (13, labels.in_progress),
        (21, labels.in_progress),
        (22, labels.in_progress),
        (24, labels.in_progress),
        (32, labels.in_progress),
        (18, labels.done),
        (18, labels.in_progress),
        (18, labels.needs_rework),
        (18, labels.operator_queue),
        (18, labels.pr_open),
        (18, labels.queued),
        (18, labels.review_ready),
        (18, labels.reviewing),
    ]
    assert gh.pr_labels_removed == [
        (106, "blocked"),
        (107, mergequeue_label),
        (108, mergequeue_label),
        (108, mergequeue_label),
    ]
    assert gh.pr_labels_added == []
    assert gh.closed_issues == [11]

    actual_issues = {key: dict(value) for key, value in new_state["issues"].items()}
    _assert_iso8601_and_drop(actual_issues, "18", "terminal_since")
    assert actual_issues == {
        "11": {"merge_alert": "OK", "number": 11, "status": "closed"},
        "12": {"pr_number": 102},
        "13": {
            "merge_alert": "OK",
            "number": 13,
            "pr_number": 103,
            "status": "open_passive",
        },
        "14": {"number": 14, "pr_number": 109, "status": "open_passive"},
        "18": {
            "escalation_reason": "mergequeue_wedged",
            "escalation_reasons_seen": ["mergequeue_wedged"],
            "merge_alert": "OK",
            "number": 18,
            "reason_class": "judgment",
            "status": "escalated",
        },
        "24": {"status": "escalated"},
        "32": {"status": "closed"},
        "33": {},
    }

    actual_prs = {key: dict(value) for key, value in new_state["prs"].items()}
    _assert_iso8601_and_drop(actual_prs, "101", "merged_at")
    cleared_review_claim = {
        "review_dispatch_failed_at": None,
        "review_dispatch_pending_at": None,
        "review_dispatch_status": None,
        "review_dispatched_at": None,
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }
    assert actual_prs == {
        "101": {
            **cleared_review_claim,
            "issue_number": 11,
            "number": 101,
            "status": "merged",
        },
        "102": {
            **cleared_review_claim,
            "issue_number": 12,
            "number": 102,
            "status": "closed",
        },
        "103": {"issue_number": 13, "status": "open_passive"},
        "107": {"mergequeue_revoked_reason": "not_approved"},
        "108": {"mergequeue_revoked_reason": "mergequeue_wedged"},
        "110": {"issue_number": 777, "number": 110},
    }

    assert state == input_state_before
    assert "18" not in state["issues"]
    assert state["issues"]["24"] == {"status": "escalated"}
    assert new_state["issues"]["18"]["status"] == "escalated"


def _counting_wrapper(
    monkeypatch: pytest.MonkeyPatch, attribute: str, counts: dict[str, int], key: str
) -> None:
    original = getattr(reconcile_module, attribute)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        counts[key] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(reconcile_module, attribute, wrapper)


def test_fixing_reconcile_pass_list_read_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, gh, state = _round_fixture()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    save_state(paths.state_file, state)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    counts = {"prs": 0, "issues": 0, "validator": 0}
    for attribute, key in (
        ("_fetch_prs", "prs"),
        ("_fetch_issues", "issues"),
        ("build_branch_issue_validator", "validator"),
    ):
        _counting_wrapper(monkeypatch, attribute, counts, key)

    result = app.reconcile(fix=True)

    # These counts are today's repeated list-walk cost, not a target; the
    # snapshot unit lowers them.
    assert counts == {"prs": 8, "issues": 2, "validator": 2}
    assert result.data["drift_before"] == 21
    assert gh.commit_check_runs_calls == [
        "sha-106",
        "sha-108",
        "sha-108",
        "sha-106",
        "sha-108",
        "sha-108",
    ]
