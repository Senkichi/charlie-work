from __future__ import annotations

import dataclasses
import json
import pytest
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from typing import Any
from _reconcile_fixtures import (
    FakeGitHub,
    _EmptyStdoutGitHub,
    _issue,
    _pr,
)
from charlie_work.config import (
    LabelConfig,
    OrchestratorConfig,
    ReconcilePassConfig,
)
from charlie_work.file_lock import try_acquire_byte_range_lock
from charlie_work.github import (
    GitHubError,
    _LIST_LIMIT as github_list_limit,
)
from charlie_work.instrumentation import read_event_log
from charlie_work.paths import (
    resolved_layout,
    runtime_paths,
)
from charlie_work.reconcile import (
    ACTIVE_STATE_STATUSES,
    DORMANT_CONVERGENCE_EXCLUDED_STATUSES,
    DriftItem,
    _LABEL_CORROBORATING_STATUSES,
    _LABEL_STALE_STATUSES,
    _fetch_issues,
    _fetch_prs,
    _normalize_reconcile_issue,
    _normalize_reconcile_pr,
    apply_fixes,
    detect_drift,
    _LIST_LIMIT as reconcile_list_limit,
)
from charlie_work.state import (
    empty_state,
    load_state,
)
from charlie_work.workflow import OrchestratorApp


_config_labels = LabelConfig()


def test_drift_item_carries_no_worker_only_fields() -> None:
    fields = dataclasses.fields(DriftItem)
    assert [field.name for field in fields] == [
        "kind",
        "issue_number",
        "pr_number",
        "detail",
        "fix_actions",
        "remove_labels",
        "add_labels",
        "new_status",
        "mergequeue_revoked_reason",
    ]
    assert {field.name for field in fields} == {
        "kind",
        "issue_number",
        "pr_number",
        "detail",
        "fix_actions",
        "remove_labels",
        "add_labels",
        "new_status",
        "mergequeue_revoked_reason",
    }
    assert DriftItem.__dataclass_params__.frozen is True


def test_reconcile_event_payload_has_no_reason_or_failure_kind(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    item = DriftItem(
        kind="issue_active_label_no_open_pr",
        issue_number=17,
        pr_number=None,
        detail="issue #17 carries active labels but no PR links to it",
        fix_actions=(f"remove label '{config.labels.in_progress}' from issue #17",),
        remove_labels=(config.labels.in_progress,),
        add_labels=(config.labels.ready,),
    )
    object.__setattr__(item, "reason", "dead_session_no_open_pr")
    object.__setattr__(item, "failure_kind", "provider_throttle")
    gh = FakeGitHub(prs=[], issues=[_issue(17, [config.labels.in_progress])])
    state_path = tmp_path / "state.json"

    apply_fixes(gh, empty_state(), [item], config, state_path=state_path)

    events = [event for event in read_event_log(state_path) if event["kind"] == "reconcile"]
    assert len(events) == 1
    assert set(events[0]["payload"]) == {
        "kind",
        "issue_number",
        "pr_number",
        "fix_actions",
        "detail",
    }


def _raw_rest_pr(
    number: int,
    state: str = "open",
    *,
    merged: bool = False,
    merged_at: str | None = None,
    closed_at: str | None = None,
    head_ref: str = "agent/issue-1-x",
    head_repo: str | None = "owner/test-repo",
    base_repo: str | None = "owner/test-repo",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"pr {number}",
        "html_url": f"https://example.test/pull/{number}",
        "head": {
            "ref": head_ref,
            "sha": f"sha-{number}",
            "repo": {"full_name": head_repo} if head_repo is not None else None,
        },
        "base": {
            "ref": "main",
            "sha": "base-sha",
            "repo": {"full_name": base_repo} if base_repo is not None else None,
        },
        "body": "",
        "state": state,
        "labels": [],
        "merged": merged,
        "merged_at": merged_at,
        "closed_at": closed_at,
    }


def test_fetch_prs_normalizes_raw_rest_pulls() -> None:
    closed_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    merged = _raw_rest_pr(1, state="closed", merged_at="2026-08-05T00:00:00Z")
    open_same = _raw_rest_pr(2, state="open")
    cross = _raw_rest_pr(
        3,
        state="open",
        head_ref="fork/issue-3-x",
        head_repo="fork/test-repo",
        base_repo="owner/test-repo",
    )
    deleted_fork = _raw_rest_pr(4, state="open", head_repo=None)
    closed_unmerged = _raw_rest_pr(5, state="closed", closed_at=closed_at)
    gh = FakeGitHub(prs=[merged, open_same, cross, deleted_fork, closed_unmerged], issues=[])

    result = _fetch_prs(gh)

    assert len(result) == 5
    assert result[0]["state"] == "MERGED"
    assert result[0]["headRefName"] == "agent/issue-1-x"
    assert result[0]["url"] == "https://example.test/pull/1"
    assert result[1]["isCrossRepository"] is False
    assert result[2]["isCrossRepository"] is True
    assert result[3]["isCrossRepository"] is None
    assert all("headRefName" in pr for pr in result)
    assert result[4]["closedAt"] == closed_at
    assert result[4]["state"] == "CLOSED"
    assert result[0]["closedAt"] is None
    assert result[1]["closedAt"] is None
    assert all("closedAt" in pr for pr in result)


def test_normalize_reconcile_pr_is_idempotent_on_gh_shape() -> None:
    normalized = _pr(1, "OPEN")
    assert _normalize_reconcile_pr(normalized) is normalized


def test_fetch_issues_filters_pull_requests_and_maps_url() -> None:
    raw_issue = {
        "number": 1,
        "title": "issue 1",
        "html_url": "https://example.test/issues/1",
        "body": "",
        "labels": [{"name": "ready"}],
        "state": "open",
    }
    raw_pr = {
        "number": 2,
        "title": "pr 2",
        "html_url": "https://example.test/pull/2",
        "body": "",
        "labels": [],
        "state": "open",
        "pull_request": {"url": "https://example.test/pull/2"},
    }
    gh = FakeGitHub(prs=[], issues=[raw_issue, raw_pr])

    result = _fetch_issues(gh)

    assert len(result) == 1
    assert result[0]["number"] == 1
    assert result[0]["url"] == "https://example.test/issues/1"
    assert _normalize_reconcile_issue(raw_issue)["url"] == "https://example.test/issues/1"


def test_corroborating_status_suppresses_both_sub_cases_not_just_stale_active() -> None:
    config = OrchestratorConfig()
    issue_labels = [config.labels.needs_rework]

    assert set(issue_labels) - {config.labels.pr_open, config.labels.reviewing}, (
        "fixture must arm the stale_active sub-case"
    )
    assert config.labels.pr_open not in issue_labels, "fixture must arm the needs_pr_open sub-case"

    gh = FakeGitHub(
        prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
        issues=[_issue(30, issue_labels)],
    )
    state = empty_state()
    state["issues"]["30"] = {"number": 30, "status": "rework_requested"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "issue_active_label_with_open_pr"] == []


def test_needs_pr_open_still_fires_when_the_issue_has_no_state_entry() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
        issues=[_issue(30, [])],
    )
    state = empty_state()
    assert "30" not in state["issues"], "fixture must leave tracked_status None"

    matches = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "issue_active_label_with_open_pr"
    ]

    assert len(matches) == 1
    assert matches[0].add_labels == (config.labels.pr_open,)


def test_label_stale_statuses_stays_derived_from_active_state_statuses() -> None:
    assert _LABEL_CORROBORATING_STATUSES == ACTIVE_STATE_STATUSES - _LABEL_STALE_STATUSES

    assert _LABEL_STALE_STATUSES <= ACTIVE_STATE_STATUSES

    assert _LABEL_CORROBORATING_STATUSES, "protected set must not be empty"

    assert "rework_requested" in _LABEL_CORROBORATING_STATUSES
    assert "dispatch_failed" not in _LABEL_CORROBORATING_STATUSES

    assert "escalated" in _LABEL_CORROBORATING_STATUSES
    assert "escalated" in DORMANT_CONVERGENCE_EXCLUDED_STATUSES


def test_escalated_issue_never_reaches_the_open_pr_self_heal() -> None:
    config = OrchestratorConfig()

    def probe(status: str) -> list[str]:
        gh = FakeGitHub(
            prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
            issues=[_issue(30, [config.labels.needs_rework])],
        )
        state = empty_state()
        state["issues"]["30"] = {"number": 30, "status": status}
        return [item.kind for item in detect_drift(gh, state, config)]

    assert "issue_active_label_with_open_pr" in probe("dispatch_failed")

    escalated_kinds = probe("escalated")
    assert "issue_active_label_with_open_pr" not in escalated_kinds
    assert "escalated_labels_converged" in escalated_kinds


def test_blocked_issue_never_reaches_the_open_pr_self_heal() -> None:
    config = OrchestratorConfig()

    def probe(status: str) -> list[DriftItem]:
        gh = FakeGitHub(
            prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
            issues=[_issue(30, [config.labels.needs_rework])],
        )
        state = empty_state()
        state["issues"]["30"] = {"number": 30, "status": status}
        return detect_drift(gh, state, config)

    control_kinds = [item.kind for item in probe("dispatch_failed")]
    assert "issue_active_label_with_open_pr" in control_kinds

    blocked_items = probe("blocked")
    blocked_kinds = [item.kind for item in blocked_items]
    assert "issue_active_label_with_open_pr" not in blocked_kinds
    assert "escalated_labels_converged" in blocked_kinds

    converged = next(item for item in blocked_items if item.kind == "escalated_labels_converged")
    assert converged.add_labels == (config.labels.human_needed,)
    assert "'blocked'" in converged.detail
    assert "'escalated'" not in converged.detail


def test_reconcile_and_github_share_list_limit_constant() -> None:
    assert reconcile_list_limit == github_list_limit


def test_transition_failed_add_returns_partial_failure() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[],
        fail_add_labels={(10, config.labels.done)},
    )

    result = transition(gh, config.labels, 10, "merged", state_path=None)

    assert result.outcome == TO.PARTIAL_FAILURE
    assert (10, config.labels.done) in result.add_failures
    assert len(result.remove_failures) == 0


def test_transition_failed_remove_returns_partial_failure() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[],
        fail_remove_labels={(10, config.labels.in_progress)},
    )

    result = transition(gh, config.labels, 10, "merged", state_path=None)

    assert result.outcome == TO.PARTIAL_FAILURE
    assert (10, config.labels.in_progress) in result.remove_failures
    assert len(result.add_failures) == 0


def test_transition_no_labels_returns_nothing_changed() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])

    result = transition(gh, config.labels, 10, "blocked", state_path=None)

    assert result.outcome == TO.APPLIED
    assert len(result.add_failures) == 0
    assert len(result.remove_failures) == 0


def test_terminal_transition_clears_sibling_workflow_labels() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(852, [config.labels.human_needed])],
    )

    result = transition(gh, config.labels, 852, "merged", state_path=None)

    assert result.outcome == TO.APPLIED
    assert len(result.add_failures) == 0
    assert len(result.remove_failures) == 0

    assert (852, config.labels.done) in gh.labels_added

    assert (852, config.labels.queued) in gh.labels_removed
    assert (852, config.labels.in_progress) in gh.labels_removed
    assert (852, config.labels.pr_open) in gh.labels_removed
    assert (852, config.labels.reviewing) in gh.labels_removed
    assert (852, config.labels.needs_rework) in gh.labels_removed
    assert (852, config.labels.human_needed) in gh.labels_removed

    assert (852, config.labels.done) not in gh.labels_removed


def test_merged_transition_removes_merge_hold_label() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(10, [config.labels.merge_hold, config.labels.in_progress])],
    )

    result = transition(gh, config.labels, 10, "merged", state_path=None)

    assert result.outcome == TO.APPLIED
    assert (10, config.labels.done) in gh.labels_added
    assert (10, config.labels.merge_hold) in gh.labels_removed
    assert (10, config.labels.in_progress) in gh.labels_removed


def test_closed_unmerged_transition_removes_merge_hold_label() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[
            _issue(10, [config.labels.merge_hold, config.labels.pr_open, config.labels.ready])
        ],
    )

    result = transition(gh, config.labels, 10, "closed_unmerged", state_path=None)

    assert result.outcome == TO.APPLIED
    assert (10, config.labels.merge_hold) in gh.labels_removed
    assert (10, config.labels.pr_open) in gh.labels_removed
    assert (10, config.labels.ready) in gh.labels_removed


@pytest.mark.parametrize(
    "event,expected_add",
    [
        ("review_started", (_config_labels.pr_open, _config_labels.reviewing)),
        ("rework_requested", (_config_labels.needs_rework,)),
        ("review_approved", (_config_labels.pr_open,)),
        ("escalated", (_config_labels.human_needed,)),
    ],
)
def test_non_terminal_transition_preserves_merge_hold_label(
    event: str, expected_add: tuple[str, ...]
) -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(10, [config.labels.merge_hold, config.labels.in_progress])],
    )

    result = transition(gh, config.labels, 10, event, state_path=None)

    assert result.outcome == TO.APPLIED
    for label in expected_add:
        assert (10, label) in gh.labels_added
    assert (10, config.labels.merge_hold) not in gh.labels_removed


def test_mutation_gate_transition_ignoring_result_fails() -> None:
    from charlie_work.labels import transition, TransitionOutcome as TO

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[],
        fail_add_labels={(10, config.labels.done)},
    )

    result = transition(gh, config.labels, 10, "merged", state_path=None)

    assert result.outcome == TO.PARTIAL_FAILURE, (
        "Transition should report PARTIAL_FAILURE when add fails - this gate prevents "
        "reverting to fire-and-forget behavior"
    )


def test_mutation_gate_apply_fixes_false_success_fails() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[],
        fail_remove_labels={(20, config.labels.pr_open)},
    )
    state = empty_state()

    drift = [
        DriftItem(
            kind="closed_unmerged_pr_active_labels",
            issue_number=20,
            pr_number=2,
            detail="PR #2 closed without merging",
            fix_actions=(f"remove label '{config.labels.pr_open}' from issue #20",),
            remove_labels=(config.labels.pr_open,),
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    reconcile_events = [e for e in new_state["events"] if e["kind"] == "reconcile"]
    assert len(reconcile_events) == 1

    event = reconcile_events[0]
    assert "label_write_failed: true" in event["payload"]["fix_actions"], (
        "Label write failure must be recorded in event - this gate prevents "
        "reporting failures as successes"
    )


def test_reconcile_deferred_when_graphql_rate_limit_below_threshold(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[_pr(1, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress])],
        rate_limit_sufficient=False,
        rate_limit_remaining=100,
        rate_limit_reset=1234567890,
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.reconcile()

    assert result.ok is True
    assert result.data["deferred_reason"] == "graphql_rate_limit"
    assert result.data["graphql_remaining"] == 100
    assert result.data["graphql_reset"] == 1234567890
    assert ("all_pull_requests", "all") not in gh.listing_calls
    assert ("all_issues",) not in gh.listing_calls
    state = load_state(paths.state_file)
    events = [e for e in state.get("events", []) if e["kind"] == "graphql_rate_limit_deferred"]
    assert len(events) == 1
    assert events[0]["payload"]["remaining"] == 100


def test_reconcile_defensive_graphql_budget_error_emits_event(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[_pr(1, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress])],
        rate_limit_sufficient=True,
        rate_limit_remaining=100,
        rate_limit_reset=1234567890,
    )
    call_count = 0

    def toggling_check(threshold: int) -> tuple[bool, int, int | None]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return (True, 100, 1234567890)
        return (False, 50, 1234567890)

    gh.check_graphql_rate_limit = toggling_check
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.reconcile(fix=True)

    assert result.ok is True
    assert result.data["deferred_reason"] == "graphql_rate_limit"
    assert result.data["graphql_remaining"] == 50
    assert result.data["graphql_reset"] == 1234567890
    assert gh.listing_calls == [("all_pull_requests", "all"), ("all_issues",)]
    state = load_state(paths.state_file)
    events = [e for e in state.get("events", []) if e["kind"] == "reconcile_pass_deferred"]
    assert len(events) == 1
    assert events[0]["payload"]["remaining"] == 50
    assert events[0]["payload"]["fix"] is True
    assert events[0]["payload"]["deferred_reason"] == "graphql_rate_limit"
    log_events = [
        e for e in read_event_log(paths.state_file) if e["kind"] == "reconcile_pass_deferred"
    ]
    assert len(log_events) == 1
    assert log_events[0]["payload"]["remaining"] == 50


def test_reconcile_fix_deferred_when_supervisor_lock_held(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[_pr(1, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress])],
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)

    supervisor_lock_path = paths.root / "supervisor.lock"
    supervisor_lock = try_acquire_byte_range_lock(supervisor_lock_path)
    assert supervisor_lock is not None, "test setup could not acquire supervisor lock"
    try:
        result = app.reconcile(fix=True)
    finally:
        supervisor_lock.release()

    assert result.ok is True
    assert result.data.get("pass_skipped") is True
    assert result.data.get("reason") == "supervisor_lock_held"


def test_fetch_prs_raises_rather_than_degrading_to_empty_list() -> None:
    with pytest.raises(GitHubError, match="refusing to treat an unreadable"):
        _fetch_prs(_EmptyStdoutGitHub())  # type: ignore[arg-type]


def test_fetch_issues_raises_rather_than_degrading_to_empty_list() -> None:
    with pytest.raises(GitHubError, match="refusing to treat an unreadable"):
        _fetch_issues(_EmptyStdoutGitHub())  # type: ignore[arg-type]


def test_reconcile_dry_run_fix_does_not_mutate_local_state(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[_pr(1, "MERGED", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress, config.labels.reviewing])],
    )
    state = empty_state()
    state["prs"]["1"] = {
        "number": 1,
        "issue_number": 10,
        "status": "reviewing",
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
    }
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(json.dumps(state), encoding="utf-8")

    reviews_dir = resolved_layout(config, tmp_path).reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    checkout_path = reviews_dir / "pr-1"
    checkout_path.mkdir(parents=True, exist_ok=True)

    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=True)
    result = app.reconcile(fix=True)

    assert result.ok is True
    assert result.data["drift_before"] == 1
    assert result.data["fixed"] is False
    assert "dry-run" in result.message.lower()
    assert checkout_path.exists()

    after_state = json.loads(paths.state_file.read_text(encoding="utf-8"))
    assert after_state["prs"]["1"]["status"] == "reviewing"


def test_maybe_reconcile_drift_dry_run_does_not_mutate_local_state(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        reconcile_pass=ReconcilePassConfig(enabled=True, interval_minutes=30)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[_pr(1, "MERGED", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress, config.labels.reviewing])],
    )
    state = empty_state()
    state["prs"]["1"] = {
        "number": 1,
        "issue_number": 10,
        "status": "reviewing",
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
    }
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(json.dumps(state), encoding="utf-8")

    reviews_dir = resolved_layout(config, tmp_path).reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    checkout_path = reviews_dir / "pr-1"
    checkout_path.mkdir(parents=True, exist_ok=True)

    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=True)
    app._maybe_reconcile_drift()

    assert checkout_path.exists(), "dry-run reconcile pass removed the review checkout"

    after_state = json.loads(paths.state_file.read_text(encoding="utf-8"))
    assert after_state["prs"]["1"]["status"] == "reviewing"
    assert after_state["prs"]["1"]["review_dispatch_status"] == "review_dispatch_dispatched"

    assert gh.labels_added == []
    assert gh.labels_removed == []

    events = after_state.get("events", [])
    completed = [e for e in events if str(e.get("kind", "")).startswith("reconcile_pass")]
    assert completed == [], (
        f"dry-run reconcile pass must not write any reconcile_pass_* event "
        f"to state.json (issue #1324 WriteGate invariant), found: {completed}"
    )
    assert json.loads(paths.state_file.read_text(encoding="utf-8")) == state, (
        "dry-run reconcile pass must leave state.json byte-identical to the "
        "pre-pass seed (issue #1324 WriteGate invariant)"
    )


def test_reconcile_dry_run_without_fix_still_reports_drift(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[_pr(1, "MERGED", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress, config.labels.reviewing])],
    )
    state = empty_state()
    state["prs"]["1"] = {
        "number": 1,
        "issue_number": 10,
        "status": "reviewing",
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatched_at": "2026-07-20T00:00:00Z",
    }
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(json.dumps(state), encoding="utf-8")

    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=True)
    result = app.reconcile(fix=False)

    assert result.ok is False
    assert result.data["drift_before"] == 1
    assert result.data["fixed"] is False
    assert "read-only; pass --fix to repair" in result.message
    assert "(dry-run" not in result.message

    after_state = json.loads(paths.state_file.read_text(encoding="utf-8"))
    assert after_state["prs"]["1"]["status"] == "reviewing"
