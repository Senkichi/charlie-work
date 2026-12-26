from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _escalation_reason_scan import _mechanical_escalation_reasons

from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    _REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
    load_state,
    save_state,
    state_lock,
)
from charlie_work.unescalate_reset_fields import (
    ISSUE_BUDGET_RESET_BY_ESCALATION_REASON,
    REWORK_BUDGET_RESET_BY_ESCALATION_REASON,
)

from _review_fixtures import (
    _dispatch_reviews_app,
    _fake_claude_worker_record,
    _write_review_packet,
)
from _unescalate_fixtures import _app, _events


def test_sweep_resets_review_dispatch_attempt_budget_on_first_clear(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "max_review_dispatch_attempts_exceeded",
            "review_dispatch_attempt_count": 3,
            "review_dispatch_attempt_last_head": "sha-escalated-head",
            "review_turn_limit_miss_streak": 2,
            "request_changes_count": 3,
            "no_op_rework_attempts": 2,
            "conflict_rework_attempts": 1,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "max_review_dispatch_attempts_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["review_dispatch_attempt_count"] == 0
    assert "review_dispatch_attempt_last_head" not in pr_456
    assert pr_456["review_turn_limit_miss_streak"] == 2
    assert pr_456["request_changes_count"] == 3
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["conflict_rework_attempts"] == 1
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    issue_123 = state["issues"]["123"]
    assert issue_123["rework_budget_reset_for_terminal_since"] == "2026-08-14T12:00:00Z"
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is True
    assert cleared[0]["payload"]["rework_budget_reset_needed"] is True


def test_sweep_resets_turn_limit_miss_streak_and_rebaselines_head(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "max_consecutive_turn_limit_misses_exceeded",
            "review_turn_limit_miss_streak": 3,
            "review_dispatch_attempt_last_head": "sha-escalated-head",
            "review_dispatch_attempt_count": 3,
            "request_changes_count": 4,
            "no_op_rework_attempts": 2,
            "conflict_rework_attempts": 1,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "max_consecutive_turn_limit_misses_exceeded",
            "reason_class": "mechanical",
            "terminal_since": "2026-08-14T12:00:00Z",
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    pr_456 = state["prs"]["456"]
    assert pr_456["review_turn_limit_miss_streak"] == 0
    assert "review_dispatch_attempt_last_head" not in pr_456
    assert pr_456["review_dispatch_attempt_count"] == 0
    assert pr_456["request_changes_count"] == 4
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["conflict_rework_attempts"] == 1
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is True
    assert cleared[0]["payload"]["rework_budget_reset_needed"] is True


def test_streak_clear_then_dispatch_pass_redispatches_instead_of_reescalating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _dispatch_reviews_app(tmp_path)
    _write_review_packet(tmp_path, 456, "sha-abc123")
    stale_failed_at = (
        (datetime.now(UTC) - timedelta(minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES + 5))
        .isoformat()
        .replace("+00:00", "Z")
    )
    terminal_since = (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "max_consecutive_turn_limit_misses_exceeded",
            "review_turn_limit_miss_streak": 3,
            "review_dispatch_attempt_count": 3,
            "review_dispatch_attempt_last_head": "sha-abc123",
            "review_dispatch_status": "review_dispatch_failed",
            "review_dispatch_failed_at": stale_failed_at,
            "review_dispatch_pending_at": None,
            "review_dispatched_at": None,
            "reviewer_pid": None,
            "reviewer_process_start_time": None,
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "escalated",
            "escalation_reason": "max_consecutive_turn_limit_misses_exceeded",
            "reason_class": "mechanical",
            "terminal_since": terminal_since,
        }
        save_state(app.paths.state_file, state)

    app._maybe_deescalate_mechanical()

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    assert "escalation_reason" not in state["issues"]["123"]

    launched: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_launch(*args: Any, **kwargs: Any) -> Any:
        launched.append((args, kwargs))
        return _fake_claude_worker_record(456, "agent/issue-123-fix-search")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert _events(state, "review_dispatch_escalated") == []
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    pr_456 = state["prs"]["456"]
    assert pr_456.get("status") != "escalated"
    assert int(pr_456["review_dispatch_attempt_count"]) == 1
    assert pr_456["review_dispatch_status"] == "review_dispatch_dispatched"
    assert len(launched) == 1


_NO_COUNTER_ALLOWLIST: dict[str, str] = {
    "dead_dispatched_worker_reap": (
        "Fires when a dispatched worker's sidecar ages past "
        "watchdog.dead_dispatched_reap_minutes; the guard is wall-clock "
        "drift on a live claim, not a resettable counter."
    ),
    "worker_declared_blocked": ("Worker self-reported a blocked state; event-driven, no counter."),
    "zero_artifact_dispatch_loop": (
        "Detected from sessions-dir artifacts "
        "(_is_zero_artifact_dispatch_loop), not a state.json counter."
    ),
    "cross_repo_hop": (
        "Deterministic failure kind: the worker's issue scope targets "
        "another managed repo; re-dispatch repeats the hop regardless of "
        "any counter."
    ),
    "orphan_sweep_redispatch_cap_exceeded": (
        "Gated by the issue-level ``orphan_redispatch_*`` windowed "
        "bookkeeping (UNESCALATE_ISSUE_RESET_FIELDS domain, not PR "
        "fields); the sweep additionally never reaches it -- a PR-less "
        "issue skips as ``no_open_pr``."
    ),
    "infra_rerun_cap_exceeded": (
        "Gated by live infra-failed required checks -- themselves a "
        "janitor blocker, so the sweep cannot clear while the condition "
        "persists -- and by the per-head/per-run-id ``infra_rerun_"
        "attempts`` budget, which re-baselines on head change and per "
        "new run id; no flat counter to reset."
    ),
    "infra_rerun_refused": (
        "A run GitHub permanently refuses to rerun (``infra_rerun_refused`` "
        "per-head record, never re-requested) behind live infra-failed "
        "required checks -- a janitor blocker, so the sweep cannot clear "
        "while it persists; no flat counter to reset."
    ),
    "stale_checks_retrigger_exhausted": (
        "Gated by ``stale_checks_retrigger_attempts``, a per-PR monotonic "
        "retrigger budget that even the operator door deliberately does "
        "not reset (absent from UNESCALATE_PR_RESET_FIELDS) -- and the "
        "triggering condition (required checks missing) is a janitor "
        "blocker, so the sweep cannot clear while it persists."
    ),
    "worker_blocked": "Deterministic failure kind; escalates on first occurrence.",
    "worktree_unsafe_shim_dirt": "Deterministic failure kind; escalates on first occurrence.",
    "rework_branch_conflict": "Deterministic failure kind; escalates on first occurrence.",
    "provider_suspended": "Deterministic failure kind; escalates on first occurrence.",
    "local_branch_missing": (
        "Fires when the branch a local lane record points at no longer "
        "resolves to a commit; the guard is the branch ref itself, not a "
        "resettable counter."
    ),
    "local_merge_error": (
        "Fires on a local merge-gate infrastructure failure (worktree "
        "attach, base-sync exception, unresolvable suite command, merge "
        "refusal); event-driven, no counter."
    ),
    "empty_diff_zero_file": (
        "Fires once per packet head when the review packet's diff.patch is "
        "empty (zero-file PR). The re-entry guard is the head-scoped "
        "``empty_diff_operator_queued_head_sha`` marker, not a counter: it "
        "is deliberately absent from UNESCALATE_PR_RESET_FIELDS so an "
        "operator re-arm of a still-empty head never re-fires the "
        "escalation, while a new head re-routes. This sweep does NOT "
        "auto-clear it while the PR's live head still equals the marker "
        "(skip reason ``empty_diff_head_unchanged``) -- an open, mergeable, "
        "janitor-green zero-diff PR would otherwise be cleared and the "
        "marker would keep the gate silent forever -- and clears it as "
        "usual once the head moves. The route does not touch "
        "review_dispatch_attempt_count (an empty diff is not a review "
        "attempt), so there is nothing to re-arm."
    ),
    "operator_gated_check_failed": (
        "Fires when the only failed required checks are in "
        "``dispatch.operator_gated_checks`` on an issue carrying a "
        "``human_merge_labels`` label; condition-driven, no counter. The "
        "re-entry guard is the sink-status check inside the route itself "
        "(an already-escalated PR is never re-routed), the failed check is "
        "a janitor blocker so this sweep cannot clear it while the "
        "operator has not cleared the check, and it clears once the check "
        "goes green, bounded by ``max_auto_deescalations``. The route does "
        "not touch review_dispatch_attempt_count (parking a PR is not a "
        "review attempt), so there is nothing to re-arm."
    ),
    "collect_gate_exemption_needed": (
        "Fires when the Collect-only gate is the only failed required "
        "check and the bound issue body names ``labels.collect_gate_exempt`` "
        "while the PR does not carry it; condition-driven, no counter. The "
        "re-entry guard is the sink-status check inside the route itself, "
        "the failed check is a janitor blocker so this sweep cannot clear "
        "it while the operator has not applied the label and cleared the "
        "check, and it clears once the check goes green, bounded by "
        "``max_auto_deescalations``. The route does not touch "
        "review_dispatch_attempt_count (parking a PR is not a review "
        "attempt), so there is nothing to re-arm."
    ),
}

_DYNAMIC_REASON_DOMAINS: dict[str, str] = {
    "fstring:rescue_review_{*}": (
        "rescue_review_<cause> is formatted from the stored ``rescue_cause`` "
        "marker; the lane's re-entry guard is the durable one-shot "
        "``rescue_attempted`` marker, not a per-mechanism counter."
    ),
    "expr:plan.reason": (
        "``ReclaimCommit.reason`` (dead_worker_sweep.decide_dead_sessions_plan"
        ".plan_reclaim_commit, from ``RedispatchVerdict.reason``) is ``failure_kind`` for an immediate-class "
        "death, else ``redispatch_cap_exceeded``. Both domains are the same "
        "values the other scanned escalation sites carry as literals / "
        "``failure_kind``, so they are accounted for above; the plan "
        "moved the former inline conditional into a pure function. "
        "``LaunchEscalation.reason`` is the ``failure_kind`` itself."
    ),
    "expr:gate_result.reason": (
        "The pre-flight cross-repo gate emits free-form prose reasons "
        "(``cross_repo_target: ...`` / ``cross_repo_scope: ...`` with "
        "embedded paths); the lane has no per-mechanism counter."
    ),
}


def test_every_mechanical_escalation_reason_is_mapped_or_allowlisted() -> None:
    literal_reasons, dynamic_sites = _mechanical_escalation_reasons()

    mapped = set(REWORK_BUDGET_RESET_BY_ESCALATION_REASON) | set(
        ISSUE_BUDGET_RESET_BY_ESCALATION_REASON
    )
    allowlisted = set(_NO_COUNTER_ALLOWLIST)
    unaccounted = literal_reasons - mapped - allowlisted
    assert not unaccounted, (
        "mechanical escalation reason(s) with no reset-map entry and no "
        f"allowlist justification: {sorted(unaccounted)} -- if the lane "
        "gates on a per-mechanism counter, add a "
        "REWORK_BUDGET_RESET_BY_ESCALATION_REASON entry; otherwise add it "
        "to _NO_COUNTER_ALLOWLIST with a comment explaining why no "
        "counter reset applies"
    )
    stale_allowlist = allowlisted - literal_reasons
    assert not stale_allowlist, (
        f"allowlist entries no longer reachable as mechanical escalation "
        f"reasons (stale or renamed): {sorted(stale_allowlist)}"
    )
    assert dynamic_sites == set(_DYNAMIC_REASON_DOMAINS), (
        f"unexpected dynamic reason descriptors: "
        f"{sorted(dynamic_sites - set(_DYNAMIC_REASON_DOMAINS))}; "
        f"stale: {sorted(set(_DYNAMIC_REASON_DOMAINS) - dynamic_sites)}"
    )
