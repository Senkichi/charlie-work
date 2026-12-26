"""Characterization of dry-run versus live rework launch classification."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _rework_launch_facts import (
    BLOCKED_ENVIRONMENT,
    CONFLICT_FALLBACK,
    ISSUE_NUMBER,
    LIVE_HEAD_UNKNOWN,
    NO_OP_CAP,
    NO_REVIEWED_HEAD,
    PATCH_ID_UNKNOWN,
    PR_NUMBER,
    PURE_DEATH_LOOP,
    REAPABLE_WRITER,
    REVIEW_REFUSES,
    REWORK_PUSHED,
    SALVAGEABLE,
    STILL_CONFLICTING,
    SYNC_MERGE_ONLY,
    build_branch_pair,
    build_branch_site,
    build_two_branch_site,
    install_successful_worker_launcher,
)
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.worktree import SalvagePushResult

BUCKET_KEYS = (
    "salvaged_to_review",
    "routed_to_review",
    "review_blocked_retry",
    "skipped_head_indeterminate",
    "no_op_rework_escalated",
    "worker_death_escalated",
    "blocked_environment_escalated",
    "escalation_deferred_live_worker",
)


def _bucket(data: dict[str, Any], issue_number: int = ISSUE_NUMBER) -> str:
    if any(int(session["issue_number"]) == issue_number for session in data.get("sessions", [])):
        return "launch"
    for key in BUCKET_KEYS:
        if issue_number in data.get(key, []):
            return key
    return "unclassified"


@pytest.mark.parametrize(
    ("row", "dry_bucket", "live_bucket"),
    [
        (NO_REVIEWED_HEAD, "launch", "launch"),
        (LIVE_HEAD_UNKNOWN, "skipped_head_indeterminate", "skipped_head_indeterminate"),
        (NO_OP_CAP, "no_op_rework_escalated", "no_op_rework_escalated"),
        (PURE_DEATH_LOOP, "worker_death_escalated", "worker_death_escalated"),
        (BLOCKED_ENVIRONMENT, "blocked_environment_escalated", "blocked_environment_escalated"),
        (SYNC_MERGE_ONLY, "launch", "launch"),
        (PATCH_ID_UNKNOWN, "skipped_head_indeterminate", "skipped_head_indeterminate"),
        (STILL_CONFLICTING, "launch", "launch"),
        (REWORK_PUSHED, "routed_to_review", "routed_to_review"),
        # Today's dry/live disagreement: dry-run applies no reap effect.
        (REAPABLE_WRITER, "blocked_environment_escalated", "launch"),
        # Today's dry/live disagreement: dry-run applies no salvage effect.
        (SALVAGEABLE, "worker_death_escalated", "salvaged_to_review"),
        # Today's dry/live disagreement: dry-run does not invoke review().
        (REVIEW_REFUSES, "routed_to_review", "review_blocked_retry"),
    ],
)
def test_dry_and_live_buckets_per_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host,
    row: str,
    dry_bucket: str,
    live_bucket: str,
) -> None:
    dry, live = build_branch_pair(tmp_path, row, fake_host)
    if row == REAPABLE_WRITER:
        monkeypatch.setattr(
            "charlie_work.workflow._reap_idle_foreign_writer", lambda *a, **kw: True
        )
    if row == SALVAGEABLE:
        monkeypatch.setattr(
            "charlie_work.workflow.salvage_push_stranded_commits",
            lambda *a, **kw: SalvagePushResult(
                pushed=True,
                old_remote_sha="sha-old-remote",
                new_remote_sha="sha-new-remote",
                commit_count=1,
            ),
        )

    dry_result = dry.app.dispatch_rework()
    live_result = live.app.dispatch_rework()

    assert dry_result.ok, dry_result.message
    assert live_result.ok, live_result.message
    assert _bucket(dry_result.data) == dry_bucket
    assert _bucket(live_result.data) == live_bucket
    if row == SALVAGEABLE:
        assert live_result.data["routed_to_review"] == [ISSUE_NUMBER]
        assert live_result.data["review_blocked_retry"] == []


@pytest.mark.parametrize(
    ("row", "dry_counts", "live_counts"),
    [
        (NO_OP_CAP, (0, 0), (0, 0)),
        (SYNC_MERGE_ONLY, (1, 0), (1, 0)),
        (CONFLICT_FALLBACK, (1, 1), (1, 1)),
    ],
)
def test_dry_run_head_reads_are_lazy(
    tmp_path: Path,
    fake_host,
    row: str,
    dry_counts: tuple[int, int],
    live_counts: tuple[int, int],
) -> None:
    dry, live = build_branch_pair(tmp_path, row, fake_host)

    dry_result = dry.app.dispatch_rework()
    live_result = live.app.dispatch_rework()

    assert dry_result.ok, dry_result.message
    assert live_result.ok, live_result.message
    assert (len(dry.gh.pr_diff_calls), len(dry.gh.pr_view_calls)) == dry_counts
    assert (len(live.gh.pr_diff_calls), len(live.gh.pr_view_calls)) == live_counts


def test_live_pass_event_kinds_in_order(tmp_path: Path, fake_host) -> None:
    install_successful_worker_launcher(fake_host)
    site = build_two_branch_site(tmp_path)

    result = site.app.dispatch_rework()

    assert result.ok, result.message
    state = load_state(site.paths.state_file)
    assert [event["kind"] for event in state["events"]] == [
        "session_failed_escalated",
        "dispatch_rework",
    ]


@pytest.mark.parametrize("row", [NO_OP_CAP, PURE_DEATH_LOOP, BLOCKED_ENVIRONMENT])
def test_escalation_state_is_saved_before_its_label_write(tmp_path: Path, row: str) -> None:
    site = build_branch_site(tmp_path, row)

    result = site.app.dispatch_rework()

    assert result.ok, result.message
    writes = [
        (label, status) for issue, label, status in site.gh.label_statuses if issue == ISSUE_NUMBER
    ]
    assert writes, "the cap branch did not write an escalation label"
    assert {label for label, _status in writes} == {site.config.labels.operator_queue}
    assert all(status == "escalated" for _label, status in writes), writes


def test_reap_event_payload_counts_the_snapshot_blocked_tally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    install_successful_worker_launcher(fake_host)
    site = build_branch_site(tmp_path, REAPABLE_WRITER)
    monkeypatch.setattr("charlie_work.workflow._reap_idle_foreign_writer", lambda *a, **kw: True)

    result = site.app.dispatch_rework()

    assert result.ok, result.message
    state = load_state(site.paths.state_file)
    events = [
        event
        for event in state["events"]
        if event["kind"] == "dispatch_blocked_environment_reaped"
    ]
    assert len(events) == 1
    assert events[0]["payload"] == {
        "issue_number": ISSUE_NUMBER,
        "pid": 1234,
        "blocked_environment_count": 3,
        "foreign_writer_reap_count": 1,
    }


def test_dry_run_result_key_set(tmp_path: Path) -> None:
    site = build_branch_site(tmp_path, NO_REVIEWED_HEAD, dry_run=True)

    result = site.app.dispatch_rework()

    assert result.ok, result.message
    assert set(result.data) == {
        "adapter",
        "selected_count",
        "attempted_count",
        "failed_count",
        "failures",
        "deferred_by_concurrency",
        "deferred_by_concurrency_count",
        "skipped_issue_numbers",
        "sessions",
        "dispatch_results",
        "routed_to_review",
        "skipped_head_indeterminate",
        "operator_claimed_skipped",
        "no_op_rework_escalated",
        "worker_death_escalated",
        "blocked_environment_escalated",
        "escalation_deferred_live_worker",
        "rescue_issue_numbers",
    }


_COMMON_LIVE_KEYS = {
    "adapter",
    "selected_count",
    "failures",
    "deferred_by_concurrency",
    "deferred_by_concurrency_count",
    "routed_to_review",
    "skipped_head_indeterminate",
    "review_blocked_retry",
    "operator_claimed_skipped",
    "no_op_rework_escalated",
    "worker_death_escalated",
    "salvaged_to_review",
    "blocked_environment_escalated",
    "escalation_deferred_live_worker",
}
_FINAL_LIVE_KEYS = (_COMMON_LIVE_KEYS - {"adapter"}) | {
    "attempted_count",
    "failed_count",
    "label_errors",
    "session_manifest",
    "session_results",
    "sessions",
    "dispatch_results",
}


def _claim_during_issue_view(site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    original = site.gh.issue_view

    def claim_then_view(number: int):
        if number == ISSUE_NUMBER:
            with state_lock(site.paths.state_file):
                state = load_state(site.paths.state_file)
                state["issues"][str(ISSUE_NUMBER)]["status"] = "dispatched"
                save_state(site.paths.state_file, state)
        return original(number)

    monkeypatch.setattr(site.gh, "issue_view", claim_then_view)


@pytest.mark.parametrize(
    ("exit_name", "message"),
    [
        ("no_candidates", "no rework candidates found"),
        ("all_dispatched", "all rework candidates already dispatched"),
        ("no_prompts", "no valid rework prompts found"),
        ("launched", "rework dispatch complete"),
    ],
)
def test_live_result_key_sets_per_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host,
    exit_name: str,
    message: str,
) -> None:
    row = NO_OP_CAP if exit_name == "no_candidates" else NO_REVIEWED_HEAD
    site = build_branch_site(tmp_path, row)
    if exit_name == "all_dispatched":
        _claim_during_issue_view(site, monkeypatch)
    if exit_name == "no_prompts":
        (site.paths.prs / f"pr-{PR_NUMBER}" / "rework-prompt.md").unlink()
    if exit_name == "launched":
        install_successful_worker_launcher(fake_host)

    result = site.app.dispatch_rework()

    assert result.message == message
    expected = _FINAL_LIVE_KEYS if exit_name == "launched" else _COMMON_LIVE_KEYS
    assert set(result.data) == expected
