"""Regression tests for issue #1683: the auto-deescalation sweep cleared
mechanical review-dispatch escalations without resetting the counters that
gate them, so every automated clear was inert -- the very next
``dispatch_reviews`` pass re-escalated the PR (counter still at cap) without
a single new ``review_dispatch_claim``, burning ``auto_deescalation_count``
until ``deescalation_cap_exhausted`` parked the issue permanently
(live evidence: PR #1623 / issue #1614).

``REWORK_BUDGET_RESET_BY_ESCALATION_REASON`` mapped only the rework lanes'
reasons; both review-dispatch escalation reasons were absent:

- ``max_review_dispatch_attempts_exceeded`` gates on
  ``review_dispatch_attempt_count`` (workflow.py ``dispatch_reviews``).
- ``max_consecutive_turn_limit_misses_exceeded`` gates on
  ``review_turn_limit_miss_streak``.

Both counters are same-head-sensitive: ``review()``'s packet write
preserves them whenever ``review_dispatch_attempt_last_head`` matches the
packet head, and resets them only on a fresh dispatch cycle.  The reset
must therefore also pop ``review_dispatch_attempt_last_head`` so the next
packet write re-baselines the whole dispatch epoch.

The baseline pop alone does NOT re-arm the streak lane, though: the
re-baseline only fires when ``review()`` regenerates the packet, and the
normal post-clear state is a packet that is already current -- so the
sweep's clear must also zero ``review_dispatch_attempt_count`` directly
(every turn-limit miss is also a spent dispatch attempt, leaving it at
cap).  ``dispatch_reviews()``'s escalation check reads that counter
directly and never consults the baseline, so a clear that left it at cap
re-escalated under the OTHER reason before any new claim.  The
sweep-to-dispatch regression test below exercises exactly that path.

The structural guard at the bottom of this file derives the full set of
``reason_class="mechanical"`` escalation reasons reachable through
``_escalate_issue`` call sites -- including the dynamic ``failure_kind``
domain -- and asserts every one is either a map key or on a small,
commented "no per-mechanism counter exists" allowlist, so a future
mechanical lane cannot repeat this omission silently.
"""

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
    """A clear of ``max_review_dispatch_attempts_exceeded`` must zero
    ``review_dispatch_attempt_count`` -- the counter that gates the cleared
    reason -- and pop ``review_dispatch_attempt_last_head`` so the next
    ``review()`` packet write opens a fresh dispatch cycle instead of
    preserving the exhausted epoch's counter under the same head.

    Without this, a PR escalated after infrastructure-killed review
    attempts (issue #1614 / PR #1623) re-escalates on the next dispatch
    pass at the cap check with no intervening ``review_dispatch_claim``,
    and each inert clear consumes one ``auto_deescalation_count`` slot
    until the sweep's own retry cap is exhausted.
    """
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "max_review_dispatch_attempts_exceeded",
            # The gating counter at cap and its same-head baseline.
            "review_dispatch_attempt_count": 3,
            "review_dispatch_attempt_last_head": "sha-escalated-head",
            # Unrelated counters -- must NOT be reset by this lane's clear:
            # the sibling review-lane streak (it has its own reason) and the
            # rework lanes.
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
    # The gating counter is reset -- the actual #1683 fix.
    assert pr_456["review_dispatch_attempt_count"] == 0
    # The same-head baseline is gone so the next packet write re-baselines
    # (a kept baseline would preserve the exhausted epoch's counters).
    assert "review_dispatch_attempt_last_head" not in pr_456
    # Unrelated lanes untouched -- the reset is scoped to the cleared reason.
    assert pr_456["review_turn_limit_miss_streak"] == 2
    assert pr_456["request_changes_count"] == 3
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["conflict_rework_attempts"] == 1
    # Escalation cleared on both sides.
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    # The per-episode marker is stamped and the event reports the reset
    # truthfully: a counter was actually zeroed.
    issue_123 = state["issues"]["123"]
    assert issue_123["rework_budget_reset_for_terminal_since"] == "2026-08-14T12:00:00Z"
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is True
    assert cleared[0]["payload"]["rework_budget_reset_needed"] is True


def test_sweep_resets_turn_limit_miss_streak_and_rebaselines_head(
    tmp_path: Path,
) -> None:
    """A clear of ``max_consecutive_turn_limit_misses_exceeded`` must zero
    ``review_turn_limit_miss_streak`` -- the counter that gates the cleared
    reason -- AND ``review_dispatch_attempt_count`` -- the sibling-lane
    counter the next dispatch pass reads directly -- plus pop
    ``review_dispatch_attempt_last_head``.

    The direct attempt-count zero is load-bearing, not cosmetic: every
    turn-limit miss also consumed a ``review_dispatch_attempt_count``
    slot, so the attempt counter is at cap too, and
    ``dispatch_reviews()``'s escalation check reads it without consulting
    the baseline.  Relying on the popped baseline to re-zero it via
    ``review()``'s fresh-dispatch-cycle path leaves it at cap whenever
    the packet is already current -- the normal post-clear state -- so
    the next dispatch pass re-escalates under
    ``max_review_dispatch_attempts_exceeded`` before any new claim.
    """
    app = _app(tmp_path)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "escalated",
            "escalation_reason": "max_consecutive_turn_limit_misses_exceeded",
            # The gating counter at cap, plus the shared dispatch-epoch
            # baseline it is preserved under.
            "review_turn_limit_miss_streak": 3,
            "review_dispatch_attempt_last_head": "sha-escalated-head",
            # The sibling lane's counter at cap -- every miss spent an
            # attempt, so the sweep must zero it directly.
            "review_dispatch_attempt_count": 3,
            # Unrelated rework-lane counters -- must NOT be reset.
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
    # The gating counter is reset -- the actual #1683 fix.
    assert pr_456["review_turn_limit_miss_streak"] == 0
    # The shared epoch baseline is popped so both counters re-baseline on
    # the next packet write.
    assert "review_dispatch_attempt_last_head" not in pr_456
    # The sibling lane's counter is zeroed synchronously -- the deferred
    # packet-write re-baseline cannot be relied on because the packet is
    # typically already current after a clear.
    assert pr_456["review_dispatch_attempt_count"] == 0
    # Unrelated rework lanes untouched.
    assert pr_456["request_changes_count"] == 4
    assert pr_456["no_op_rework_attempts"] == 2
    assert pr_456["conflict_rework_attempts"] == 1
    # Escalation cleared on both sides.
    assert "escalation_reason" not in pr_456
    assert "escalation_reason" not in state["issues"]["123"]
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    cleared = _events(state, "deescalation_cleared")
    assert cleared[0]["payload"]["rework_budget_reset"] is True
    assert cleared[0]["payload"]["rework_budget_reset_needed"] is True


def test_streak_clear_then_dispatch_pass_redispatches_instead_of_reescalating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End-to-end regression for the round-2 finding: after the sweep clears
    ``max_consecutive_turn_limit_misses_exceeded``, the very next
    ``dispatch_reviews()`` pass must see a PR with a genuinely fresh
    dispatch budget -- claimed and launched as ONE new attempt -- not
    re-escalated under ``max_review_dispatch_attempts_exceeded`` with zero
    new ``review_dispatch_claim``s.

    This is the exact hole a baseline-pop-only re-arm leaves: the cleared
    PR's packet is already current (``review()``'s fresh-cycle re-baseline
    never fires), while ``dispatch_reviews()``'s escalation check reads
    ``review_dispatch_attempt_count`` directly and never consults
    ``review_dispatch_attempt_last_head`` -- so a still-at-cap count
    re-escalated under the sibling reason before any new dispatch attempt.
    """
    app = _dispatch_reviews_app(tmp_path)
    # Packet already current at the live head -- the normal post-clear
    # state, and the condition that makes the deferred review()
    # re-baseline unreachable.
    _write_review_packet(tmp_path, 456, "sha-abc123")
    # _escalate_issue stamps these claim fields via pr_extra when the
    # streak cap trips; age failed_at past the stale-claim timeout so the
    # cleared PR is immediately re-dispatchable (the escalation sat far
    # longer than the 5-minute claim timeout before the sweep cleared it).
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

    # Sanity: the sweep actually cleared the escalation -- otherwise the
    # dispatch pass below proves nothing about the re-arm.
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
    # The pre-fix shape: an immediate second escalation under the SIBLING
    # reason on the still-at-cap attempt counter.
    assert _events(state, "review_dispatch_escalated") == []
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    pr_456 = state["prs"]["456"]
    assert pr_456.get("status") != "escalated"
    # Exactly one new dispatch attempt since the clear -- the fresh claim
    # the re-armed budget makes possible.
    assert int(pr_456["review_dispatch_attempt_count"]) == 1
    assert pr_456["review_dispatch_status"] == "review_dispatch_dispatched"
    assert len(launched) == 1


# --- structural guard -------------------------------------------------
#
# The defect class this issue fixes is "a mechanical escalation reason
# whose lane gates on a per-mechanism counter had no map entry".  A
# hand-maintained copy of the reason list in a test would silently drift
# the moment a new lane is added, so the set checked below is DERIVED
# from the source by ``_mechanical_escalation_reasons()`` in
# ``_escalation_reason_scan`` (extracted under the file-size ratchet for
# issue #2722): every ``_escalate_issue`` call in ``charlie_work`` whose
# ``reason_class`` argument can be ``"mechanical"``, with the ``reason``
# argument resolved through local assignments, if-expression branches,
# f-strings, and function-parameter call-site propagation.  Reasons that
# cannot be reduced to a finite literal set come back as dynamic
# descriptors (``failure_kind`` domains, ``fstring:``/``expr:`` shapes);
# ``_DYNAMIC_REASON_DOMAINS`` must justify each one exactly.


# Mechanical escalation reasons with no per-mechanism PR-record counter
# for the sweep to reset.  Each entry documents why a clear needs no
# counter reset -- a NEW reason landing here must carry the same kind of
# justification, and this set must stay exactly in step with what the AST
# scan discovers (asserted both directions).
_NO_COUNTER_ALLOWLIST: dict[str, str] = {
    # --- event/condition-driven reasons; nothing counted to re-arm ---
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
    # --- DETERMINISTIC_ESCALATION_FAILURE_KINDS members: deterministic ---
    # --- failure classifications, escalated on first occurrence --    ---
    # --- there is no retry counter to re-arm.                         ---
    "worker_blocked": "Deterministic failure kind; escalates on first occurrence.",
    "worktree_unsafe_shim_dirt": "Deterministic failure kind; escalates on first occurrence.",
    "rework_branch_conflict": "Deterministic failure kind; escalates on first occurrence.",
    "provider_suspended": "Deterministic failure kind; escalates on first occurrence.",
    # --- local (no-remote) lane, issue #1844: condition-driven, no counter ---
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
    # --- review-dispatch empty-diff gate, issue #2899 ---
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
    # --- review operator-gated-check route, issue #2920 ---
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

# Dynamic ``reason`` domains that cannot be reduced to a finite literal
# set.  Each entry is keyed by the resolver's descriptor and justified in
# its value; a NEW dynamic reason expression at any mechanical call site
# fails the guard until it is justified here or made enumerable.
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
    """Structural guard for issue #1683: every ``reason_class="mechanical"``
    escalation reason reachable via ``_escalate_issue`` must either be a
    key in ``REWORK_BUDGET_RESET_BY_ESCALATION_REASON`` (its lane's gating
    counter gets re-armed on clear) or appear on the commented
    ``_NO_COUNTER_ALLOWLIST``.

    Fails on the pre-fix codebase: ``max_review_dispatch_attempts_exceeded``
    and ``max_consecutive_turn_limit_misses_exceeded`` were in neither set.
    A future mechanical lane that adds a new ``_escalate_issue`` call (or a
    new ``attempts_key``/``failure_kind`` domain member) lands here as an
    unaccounted reason instead of repeating this omission silently.
    """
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
    # The allowlist must not rot: every entry must name a genuinely
    # reachable mechanical reason.
    stale_allowlist = allowlisted - literal_reasons
    assert not stale_allowlist, (
        f"allowlist entries no longer reachable as mechanical escalation "
        f"reasons (stale or renamed): {sorted(stale_allowlist)}"
    )
    # Dynamic reason domains must be exactly the justified set -- a new
    # unbounded domain fails until justified, and a removed one drops its
    # justification with it.
    assert dynamic_sites == set(_DYNAMIC_REASON_DOMAINS), (
        f"unexpected dynamic reason descriptors: "
        f"{sorted(dynamic_sites - set(_DYNAMIC_REASON_DOMAINS))}; "
        f"stale: {sorted(set(_DYNAMIC_REASON_DOMAINS) - dynamic_sites)}"
    )
