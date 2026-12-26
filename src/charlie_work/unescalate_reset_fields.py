"""Field sets cleared when a PR/issue is re-armed after escalation.

Pure data, no I/O. Two doors consume these: the operator command
``OrchestratorApp.unescalate`` (``UNESCALATE_*_RESET_FIELDS``) and the
automated ``_maybe_deescalate_mechanical`` sweep
(``REWORK_BUDGET_RESET_BY_ESCALATION_REASON``). They must agree on each rework
lane's companion set -- counter, ``_last_head`` baseline, and the
``_stall_since``/``_stall_head`` clock -- or a re-arm leaves one of them behind
and the janitor re-escalates on its first pass (PR #1449, stale stall clock).
``tests/test_fix_unescalate.py`` derives that agreement from the map.

Extracted from ``workflow.py`` (file-size ratchet, #1442); ``OrchestratorApp``
keeps the private class-attribute aliases so call sites are unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .dead_dispatched_timer import LOCAL_PARK_DEFER_FIELDS
from .salvage_retry import RETRY_COUNT_FIELD

# PR-record bookkeeping that must not survive an operator re-arm: attempt
# counters and caches that would otherwise instantly re-escalate the PR
# (counters at cap) or feed the pipeline frozen pre-escalation data
# (janitor/CI caches — pr-lifecycle.md: escalated PRs freeze their cached
# janitor state forever, e.g. #548 showing "Tests pending" 12h after the
# checks passed).
UNESCALATE_PR_RESET_FIELDS = (
    "review_dispatch_attempt_count",
    # Issue #1351: companion baseline to review_dispatch_attempt_count.
    # Cleared on re-arm alongside the counter so the next review() for the
    # same head starts a fresh dispatch cycle (counter is 0 either way, but
    # this keeps the pair consistent with the other _last_head baselines).
    "review_dispatch_attempt_last_head",
    "review_log_unreadable_streak",
    # Issue #1808: provider api-error streak is a re-arm-scoped counter.
    "review_api_error_streak",
    # Issue #1439: turn-limit miss streak must not survive a re-arm, or
    # the cap-aware backstop would re-escalate instantly on the next
    # turn-limit death.
    "review_turn_limit_miss_streak",
    "request_changes_count",
    "conflict_rework_attempts",
    "conflict_rework_attempts_last_head",
    # Issue #2900: the merge lane's skip anchor (the head the cap escalation
    # stamped). A stale anchor would keep the skip armed after the re-arm.
    "conflict_rework_attempts_escalated_head",
    # The stall clock (_check_janitor_rework_stall, issue #765) is the
    # third companion of each rework lane, alongside the counter and the
    # _last_head baseline. Only a head change or the stall escalation
    # itself clears it -- a cap escalation does not -- so a clock started
    # during the exhausted episode survives into the re-arm. The janitor
    # then reads the stale start on its first pass and fires
    # ``*_stall_exceeded`` at attempt 1 (PR #1449: stall_since from the
    # day before, 1927 "stalled" minutes, re-escalated 13 min after
    # ``charlie unescalate``). _REWORK_BUDGET_RESET_BY_ESCALATION_REASON
    # already resets all three companions on auto de-escalation; the
    # operator door must reset the same set (tests/test_fix_unescalate.py
    # derives the required companions from that map).
    "conflict_rework_attempts_stall_since",
    "conflict_rework_attempts_stall_head",
    # Issue #2743: the queue-revert lane's whole ledger -- the cap counter and
    # its head anchor plus the rework-attempt companions the shared wrapper
    # keeps. A re-arm that left ``consecutive_mergequeue_requeues`` at cap
    # would re-block the hand-off on the very next pass, and a stale attempt
    # ledger would re-escalate without a single fresh rework cycle.
    "consecutive_mergequeue_requeues",
    "mergequeue_requeues_head_sha",
    "mergequeue_rework_attempts",
    "mergequeue_rework_attempts_last_head",
    # Issue #2900: the lane's cap-escalation head stamp.
    "mergequeue_rework_attempts_escalated_head",
    "mergequeue_rework_attempts_stall_since",
    "mergequeue_rework_attempts_stall_head",
    # Issue #1972: the local merge gate's per-kind rework counters and the
    # last-failure-kind marker (``local_merge_rework._local_route_merge_rework``).
    # A re-arm that left them behind would re-escalate on the next gate
    # failure without a single fresh rework attempt.
    "local_merge_conflict_rework_attempts",
    "local_suite_failed_rework_attempts",
    "local_suite_infra_relaunch_count",
    "local_suite_resync_count",
    "local_suite_orphan_count",
    "local_merge_rework_reason",
    # Issue #2739: the gate's "record left approved" abort streak and its
    # patch-id companion. A re-arm that left them behind would re-escalate
    # on the very next abort instead of taking a fresh bound.
    "local_gate_abort_streak",
    "local_gate_abort_streak_patch_id",
    "no_op_rework_attempts",
    "no_op_rework_attempts_last_head",
    # Issue #2900: the lane's cap-escalation head stamps (also written for
    # the no-op and mergequeue lanes by _cap_escalation_pr_extra).
    "no_op_rework_attempts_escalated_head",
    "no_op_rework_attempts_stall_since",
    "no_op_rework_attempts_stall_head",
    # Issue #2108: per-head attempt counts of the PR-body closing-keyword autofix
    # (``pr_body_closing_autofix_flow``). A re-arm that left them behind would
    # re-escalate with ``attempt_cap_exceeded`` on the next Lint-red pass even
    # when the body was fixed meanwhile.
    "closing_keyword_autofix_attempts",
    "review_dispatch_status",
    "review_dispatch_failed_at",
    "review_dispatch_pending_at",
    "review_dispatched_at",
    "reviewer_pid",
    "reviewer_process_start_time",
    "review_turn_limit_summary_posted",
    "review_miss_summary_posted",
    "janitor_ok",
    "janitor_failures",
    "janitor_warnings",
    # Same frozen-cache hazard as janitor_ok/janitor_failures above: once
    # a head is flagged never-created, the dedup marker would otherwise
    # silently suppress a fresh event even after an operator re-arms the
    # PR and the same head is still stuck.
    "ci_run_never_created_head",
    # Issue #1681: same dedup-marker hazard for the workflow_no_jobs event.
    "workflow_no_jobs_head",
    # Issue #1681: bounds the same-head re-probe; stale after a re-arm.
    "ci_absence_probed_attempts",
    "escalation_reason",
    # Issue #1461: clear the append-only escalation history so a re-arm
    # gives every lane a genuinely fresh dedup slate.
    "escalation_reasons_seen",
    "label_error",
    # Issue #1099: the per-head cross-family regeneration record used to hold
    # both spent-attempt budgets, and leaving it behind made the re-arm inert
    # (loop() read the spent counters and parked the PR again on the very
    # next pass). The auto-gate cross-family subsystem that wrote and read
    # this field was deleted along with cross_family.py (role-config phase 2,
    # track A); nothing produces or consumes this key anymore. The entry
    # stays so a re-arm on an old on-disk record still clears the stale key
    # rather than leaving it behind forever.
    "cross_family_regen",
    # Rescue tier (issue #555): rescue_attempted is the durable "used my
    # one shot" marker. Only charlie unescalate clears it (this tuple) —
    # every other code path treats a present marker as permanent.
    "rescue_attempted",
    "rescue_cause",
    "rescue_dispatched_at",
    # Issue #1132: ``charlie unescalate --pr`` did NOT clear the
    # ``foreign_issue_ref`` marker (observed: unescalate flipped
    # janitor_blocked -> open_passive but left the park in place, so the PR
    # stayed invisible). The marker is the third hidden layer under salvage
    # and head-keyed parks; an operator re-arm must clear it so the next
    # pass re-probes the linked issue instead of skipping with zero events.
    "foreign_issue_ref",
)
# Issue-record equivalents (dispatch-side caps and stale worker bookkeeping).
UNESCALATE_ISSUE_RESET_FIELDS = (
    "dispatch_failed_at",
    "redispatch_at",
    "worker_death_at",
    # Issue #1243: the orphan-sweep no-open-PR redispatch cap tracking
    # fields must reset on human un-escalate so the cap starts fresh
    # after the operator re-arms the issue.
    "orphan_redispatch_head_sha",
    "orphan_redispatch_at",
    "orphan_redispatch_counted_dispatch",
    # Issue #1917: the dead worker's failure classification must not
    # survive a re-arm — a stale provider-throttle kind would otherwise
    # exempt a later, genuinely different death from the orphan-sweep
    # timed reap and redispatch cap.
    "dead_worker_failure_kind",
    # Companion of the stamp above (when it was classified; wf-r2-s4).
    "dead_worker_failure_classified_at",
    # Issue #1993: companion of the stamp above (bounded re-arm counter).
    "throttle_reap_rearm_count",
    # Issue #1971: the bounded local-park deferral bookkeeping is per death
    # episode; a re-arm starts the deferral budget fresh.
    *LOCAL_PARK_DEFER_FIELDS,
    # wf-r2-s6 (N4): the live-handoff lane's "already routed this outcome"
    # marker; a re-arm must let the lane consider the outcome afresh.
    "live_handoff_routed_outcome_at",
    # Issue #2002: ``worker_death_failure_kinds`` (the per-death timestamp ->
    # classified-kind map written by ``_credit_worker_death``) is deliberately
    # ABSENT from this tuple: it is the forensic record of WHICH classification
    # each historical death credit carried, and the point of recording it is
    # that the attribution survives exactly this reset -- ``worker_death_at``
    # and ``dead_worker_failure_kind`` are re-armed, the map is not.
    "escalation_reason",
    # Issue #1461: clear the append-only escalation history so a re-arm
    # gives every lane a genuinely fresh dedup slate.
    "escalation_reasons_seen",
    # Issue #783: a human-authorized manual unescalate clears the reason
    # class (the escalation itself is gone) and resets the auto
    # de-escalation counter -- unlike the automated sweep, which never
    # resets its own counter (that is the oscillation guard; see
    # _maybe_deescalate_mechanical). The one-time cap-notification marker
    # must reset alongside the counter it gates: without this, a human
    # unescalate -> re-escalate -> re-hit-the-cap cycle would silently
    # suppress the second `deescalation_cap_exhausted` event because the
    # stale marker from the first cap-hit survived the reset, leaving
    # the oscillation guard's terminal state undiagnosable the second
    # time around.
    "reason_class",
    "auto_deescalation_count",
    "deescalation_cap_notified_at",
    # Issue #1093: the per-escalation-episode marker for the rework
    # budget reset must clear alongside the escalation it tracks, so a
    # manual re-arm gives the next sweep clear a clean slate.
    "rework_budget_reset_for_terminal_since",
    # Issue #1477 markers ``unescalate_cleared_reason`` /
    # ``unescalate_cleared_at`` are deliberately ABSENT from this tuple:
    # they are written BY the reset (recording which escalation_reason the
    # re-arm cleared, so an identical reason re-firing within
    # ``deescalation.identical_reason_recurrence_window_minutes`` is
    # promoted to ``reason_class="judgment"`` by the de-escalation sweep),
    # not leftover bookkeeping from the episode it ended. Listing them
    # here would only re-pop what ``stamp_unescalate_cleared_markers``
    # re-stamps immediately after; unescalate() manages the pair itself.
    "label_error",
    "worker_pid",
    "worker_process_start_time",
    "dispatched_at",
    # Issue #1602: an operator unescalate is the statement "the environment
    # is fixed" -- the same semantics a successful foreign-writer reap
    # already encodes by setting ``blocked_environment_at`` to ``[]`` at
    # the guard sites. Without clearing it here, the rework pre-check in
    # ``_dispatch_rework_impl`` (``_windowed_blocked_environment_at`` >=
    # ``max_auto_redispatch``) re-escalates with ``dispatch_blocked_environment``
    # on the very next ``rework_requested`` pass using the stale
    # timestamps from the released episode, never attempting a single new
    # dispatch. Popped (not set to ``[]``) for consistency with the other
    # windowed list fields above (``dispatch_failed_at`` etc.), whose
    # readers treat a missing key as an empty window.
    "blocked_environment_at",
    # Issue #2051: the once-per-worker cap-escalation deferral marker is
    # per-episode bookkeeping. A re-arm must clear it so a live-worker
    # deferral under the next episode's worker still emits
    # ``escalation_deferred_live_worker`` instead of being deduped against
    # a stale marker.
    "escalation_deferred_live_worker",
    # Issue #2847: the salvage-push retry budget is per stranding episode. It
    # is spent when an attempt starts and only dropped when a push lands, so
    # an episode that ends in escalation leaves it at the cap; a re-arm must
    # clear it or a later stranding on the same issue gets no retry at all.
    RETRY_COUNT_FIELD,
)

# Issue #1477 (Option A -- identical-cause recurrence is sticky): the marker
# pair ``unescalate()`` stamps on the issue entry recording WHICH
# ``escalation_reason`` a manual re-arm cleared and when. The de-escalation
# sweep's recurrence check (``_deescalate_mechanical_issue``) reads exactly
# this pair; writer and reader share these names rather than each
# hard-coding the literals.
UNESCALATE_CLEARED_REASON_KEY = "unescalate_cleared_reason"
UNESCALATE_CLEARED_AT_KEY = "unescalate_cleared_at"

# Issue #3182: the PR-record stamp ``unescalate()`` writes at the moment it
# voids a still-valid verdict. ``packet_currency.packet_body_current_for_skip``
# compares it against the packet's own ``packet_built_at``: a packet built
# BEFORE this stamp reads as not current whenever the live body hash differs
# from the packet body's, so an operator decision written into the PR body --
# the resolution the voided verdict was waiting on -- reaches the fresh review
# instead of the same-head skip re-serving the old body. Like the #1477 pair
# it is written BY the void, not leftover bookkeeping, so it is deliberately
# absent from UNESCALATE_PR_RESET_FIELDS.
UNESCALATE_VERDICT_VOIDED_AT_KEY = "unescalate_verdict_voided_at"

# Issue #3247: the head the operator released the PR at. The human-decision
# reclassification (#1642) reads it so a ``request_changes`` verdict recorded
# at this head is not parked again for the same call the operator just made.
# Written BY a ``review_blocked`` re-arm, so deliberately absent from
# UNESCALATE_PR_RESET_FIELDS. Single-use per recorded verdict: the first
# verdict recorded through ``verdict_rules.record_verdict`` drops it,
# whatever its decision or head, and any ``unescalate`` that does not
# re-stamp it drops it too -- only a ``request_changes`` verdict ever
# consults it while present.
UNESCALATE_RELEASED_HEAD_KEY = "unescalate_released_head"


def stamp_unescalate_cleared_markers(
    updated: dict[str, Any], entry: Mapping[str, Any], *, now: str
) -> dict[str, Any]:
    """Pop any stale #1477 marker pair from ``updated`` and re-stamp it.

    ``unescalate()``'s reset also zeroes ``auto_deescalation_count`` (via
    ``UNESCALATE_ISSUE_RESET_FIELDS``), which is correct only when the re-arm
    actually changed the underlying cause. Recording WHICH escalation_reason
    was cleared and when lets the de-escalation sweep recognize the identical
    reason re-firing within
    ``deescalation.identical_reason_recurrence_window_minutes`` as "the human
    just cleared the label" and promote that recurrence to
    ``reason_class="judgment"`` instead of restarting the auto-clear budget
    (the #1306/PR #1409 infinite no_op_rework loop).

    ``entry`` is the PRE-reset issue entry (its ``escalation_reason`` is what
    this re-arm cleared); ``updated`` is the post-reset entry the caller is
    building, where ``escalation_reason`` has already been popped by the
    reset tuple. The markers are deliberately NOT in the reset tuple: they
    describe this re-arm, not the episode it ended. A reset that cleared no
    reason pops any stale marker left by an earlier unescalate rather than
    letting it mis-fire on a later episode.
    """
    updated.pop(UNESCALATE_CLEARED_REASON_KEY, None)
    updated.pop(UNESCALATE_CLEARED_AT_KEY, None)
    cleared_reason = entry.get("escalation_reason")
    if isinstance(cleared_reason, str) and cleared_reason:
        updated[UNESCALATE_CLEARED_REASON_KEY] = cleared_reason
        updated[UNESCALATE_CLEARED_AT_KEY] = now
    return updated


def stamp_unescalate_released_head(
    updated: dict[str, Any], released_head: str | None
) -> dict[str, Any]:
    """End ``updated`` without the #3247 release stamp unless ``released_head`` re-stamps it.

    ``unescalate()`` runs this on every PR record it leaves behind inside the
    state lock -- the record it rebuilds for a status target and the record it
    does not rewrite because the PR was never stuck -- so a stamp survives the
    call only when the call itself minted it: a stale stamp can no longer
    exempt a later human-call finding from reclassification. ``released_head``
    is the head a ``review_blocked`` release applies to, ``None`` on every
    other unescalate. A call that returns before the lock (nothing to
    unescalate, live worker, unsafe worktree, dry run) changes nothing and
    leaves the stamp alone. Between re-arms the stamp is single-use per
    recorded verdict: ``verdict_rules.record_verdict`` drops it when the first
    verdict lands.
    """
    updated.pop(UNESCALATE_RELEASED_HEAD_KEY, None)
    if released_head:
        updated[UNESCALATE_RELEASED_HEAD_KEY] = released_head
    return updated


# Issue #1093: the de-escalation sweep's once-per-episode rework-budget
# reset must zero the per-mechanism PR counter that ACTUALLY gates the
# cleared ``escalation_reason``, not a counter belonging to a different
# lane.  ``_route_janitor_gate_failure_to_rework`` escalates with reason
# ``f"{attempts_key}_cap_exceeded"`` (or ``_stall_exceeded``) and reads
# ``attempts_key`` itself on the next pass; ``record_review`` escalates
# with ``max_rework_cycles_exceeded`` and reads ``request_changes_count``.
# Resetting ``request_changes_count`` for a ``no_op_rework_attempts_*``
# clear (the PR's own reproduction scenario) left the real gating counter
# untouched, so the router re-escalated on the very next detection -- the
# promised "fresh rework budget" never applied to the lane it serves.
#
# Each map value is ``(counters_to_zero, companions_to_pop)``: the first
# tuple names every per-mechanism counter whose over-cap value would
# re-escalate the cleared reason (or a sibling reason sharing the lane's
# dispatch epoch) on the very next detection pass, and the second names
# the lane's head-baseline (``_last_head``) and stall-clock
# (``_stall_since`` / ``_stall_head``) companions, popped so the next
# detection re-baselines instead of inheriting a stale head/stall
# snapshot from the exhausted episode.  Escalation reasons with no
# per-mechanism rework counter (e.g. ``session_failed_escalated``,
# ``worktree_unsafe``) are absent from the map: there is no rework budget
# to reset for them, so the clear resets nothing extra.
# ``auto_deescalation_count`` still independently bounds total clears
# (Issue #783 hazard (b)), so the per-episode reset cannot unbound the
# paid-session loop.
REWORK_BUDGET_RESET_BY_ESCALATION_REASON: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # Each lane's companion list now also pops the cap-escalation head stamp
    # (issue #2900) ``_cap_escalation_pr_extra`` writes: a re-arm that left
    # it behind would keep the merge lane's conflict-cap skip armed.
    "max_rework_cycles_exceeded": (("request_changes_count",), ()),
    "no_op_rework_attempts_cap_exceeded": (
        ("no_op_rework_attempts",),
        (
            "no_op_rework_attempts_last_head",
            "no_op_rework_attempts_escalated_head",
            "no_op_rework_attempts_stall_since",
            "no_op_rework_attempts_stall_head",
        ),
    ),
    "no_op_rework_attempts_stall_exceeded": (
        ("no_op_rework_attempts",),
        (
            "no_op_rework_attempts_last_head",
            "no_op_rework_attempts_escalated_head",
            "no_op_rework_attempts_stall_since",
            "no_op_rework_attempts_stall_head",
        ),
    ),
    "conflict_rework_attempts_cap_exceeded": (
        ("conflict_rework_attempts",),
        (
            "conflict_rework_attempts_last_head",
            "conflict_rework_attempts_escalated_head",
            "conflict_rework_attempts_stall_since",
            "conflict_rework_attempts_stall_head",
        ),
    ),
    "conflict_rework_attempts_stall_exceeded": (
        ("conflict_rework_attempts",),
        (
            "conflict_rework_attempts_last_head",
            "conflict_rework_attempts_escalated_head",
            "conflict_rework_attempts_stall_since",
            "conflict_rework_attempts_stall_head",
        ),
    ),
    # Issue #2743: clearing either mergequeue-cap escalation must re-arm the
    # FULL lane -- the same-head queue-revert counter that gates the label
    # re-add AND the rework-attempt ledger. Resetting only the attempts would
    # leave ``consecutive_mergequeue_requeues`` at cap, so the next pass
    # re-blocks the hand-off and re-escalates without a single fresh cycle.
    "mergequeue_rework_attempts_cap_exceeded": (
        ("mergequeue_rework_attempts", "consecutive_mergequeue_requeues"),
        (
            "mergequeue_requeues_head_sha",
            "mergequeue_rework_attempts_last_head",
            "mergequeue_rework_attempts_escalated_head",
            "mergequeue_rework_attempts_stall_since",
            "mergequeue_rework_attempts_stall_head",
        ),
    ),
    "mergequeue_rework_attempts_stall_exceeded": (
        ("mergequeue_rework_attempts", "consecutive_mergequeue_requeues"),
        (
            "mergequeue_requeues_head_sha",
            "mergequeue_rework_attempts_last_head",
            "mergequeue_rework_attempts_escalated_head",
            "mergequeue_rework_attempts_stall_since",
            "mergequeue_rework_attempts_stall_head",
        ),
    ),
    # Issue #2108: the PR-body closing-keyword autofix's per-head attempt map; no
    # head-baseline or stall clock companion (the map is keyed by head itself).
    "pr_body_closing_keyword_autofix_failed": (("closing_keyword_autofix_attempts",), ()),
    # Issue #1972: the local merge gate escalates both its failure kinds under
    # one reason, so the clear re-arms BOTH counters (either kind re-tripping
    # alone re-escalates otherwise) and drops the last-failure-kind marker.
    "local_merge_rework_cap_exceeded": (
        (
            "local_merge_conflict_rework_attempts",
            "local_suite_failed_rework_attempts",
        ),
        ("local_merge_rework_reason",),
    ),
    # Issue #2127: the gate's infra-relaunch bound (timeout / summary-less
    # death); an unreset count would re-escalate on the very next infra blip.
    "local_merge_gate_infra_exhausted": (("local_suite_infra_relaunch_count",), ()),
    # Issue #2739: the gate's "record left approved" abort bound; the
    # patch-id companion is popped so a re-arm re-baselines the streak
    # rather than comparing against the exhausted episode's verdict.
    "local_gate_abort_streak_exceeded": (
        ("local_gate_abort_streak",),
        ("local_gate_abort_streak_patch_id",),
    ),
    # Issue #1683: the review-dispatch lanes were missing from this map
    # entirely, so every automated clear of either reason was inert -- the
    # gating counter stayed at cap, the next dispatch pass re-escalated
    # without a single new ``review_dispatch_claim``, and the inert clears
    # burned ``auto_deescalation_count`` until ``deescalation_cap_exhausted``
    # parked the issue (PR #1623 / issue #1614).
    #
    # Both review counters are same-head-sensitive: ``review()``'s packet
    # write preserves ``review_dispatch_attempt_count`` and
    # ``review_turn_limit_miss_streak`` while
    # ``review_dispatch_attempt_last_head`` matches the packet head, and
    # resets them only on a fresh dispatch cycle.  ``review_dispatch_
    # attempt_last_head`` is therefore a companion of BOTH lanes: popping
    # it forces the next packet write down the fresh-cycle path, which
    # re-baselines the whole dispatch epoch.
    #
    # The baseline pop alone is NOT sufficient re-arm for the streak
    # lane, though -- it only takes effect if ``review()`` actually
    # regenerates the packet, and the normal post-clear state is a packet
    # that is already current (``loop()``'s same-head skip never rebuilds
    # it), so the deferred re-baseline never fires.  Meanwhile
    # ``dispatch_reviews()``'s escalation check reads
    # ``review_dispatch_attempt_count`` directly and never consults the
    # baseline.  Every turn-limit miss also consumed a dispatch attempt,
    # so the count is typically at cap when the streak cap trips: the
    # streak lane must zero BOTH counters synchronously at clear time, or
    # the next dispatch pass re-escalates under
    # ``max_review_dispatch_attempts_exceeded`` before any new claim --
    # burning a second ``auto_deescalation_count`` slot per real recovery.
    "max_review_dispatch_attempts_exceeded": (
        ("review_dispatch_attempt_count",),
        ("review_dispatch_attempt_last_head",),
    ),
    "max_consecutive_turn_limit_misses_exceeded": (
        ("review_turn_limit_miss_streak", "review_dispatch_attempt_count"),
        ("review_dispatch_attempt_last_head",),
    ),
}

# Issue #2101: the issue-record twin of the map above.  Some mechanical
# escalations are gated by a windowed list on the ISSUE entry rather than a
# PR counter.  ``redispatch_cap_exceeded`` (the no-op rework cap) trips on
# ``len(redispatch_at) > cap``; clearing it without dropping ``redispatch_at``
# left the cap exhausted, so the next detection re-escalated and the inert
# clears burned ``auto_deescalation_count`` (issue #2060: 2 clears, 0
# ``dispatch_rework``).  Values are issue-entry fields popped once per
# escalation episode alongside the PR-field reset; all of them must also be in
# ``UNESCALATE_ISSUE_RESET_FIELDS`` so the operator door stays in agreement.
ISSUE_BUDGET_RESET_BY_ESCALATION_REASON: dict[str, tuple[str, ...]] = {
    "redispatch_cap_exceeded": ("redispatch_at",),
    # The remaining dispatch-side windowed caps gate identically (a full
    # issue-entry timestamp window re-trips on the next dispatch attempt), so
    # an inert clear would burn ``auto_deescalation_count`` the same way.
    # Issue #3587: death loops fill both windows; the unchanged-head no-op tally reads redispatch_at, so a deaths-only clear re-escalates as redispatch_cap_exceeded.
    "worker_death_loop": ("worker_death_at", "redispatch_at"),
    "dispatch_blocked_environment": ("blocked_environment_at",),
    "dispatch_failed_cap_exceeded": ("dispatch_failed_at",),
}
