"""Dead-worker-reap loop-body delegate moved out of ``OrchestratorApp``.

Track 2 Phase B, leaf L06 (issue #1637; design doc
``docs/design/2026-09-04-orchestratorapp-mikado-graph-and-delegation-plan.md``,
Sections 3.1/3.2). ``_loop_body`` relocated verbatim from
``charlie_work.workflow``; ``workflow_delegation._install_delegates``
re-attaches the top-level ``def`` unwrapped onto ``OrchestratorApp`` (``self``
binds through the descriptor protocol exactly as a lexical method did).

Names reached through ``_wf.`` (module-object seam, design Section 3.1 rule 2,
#1627): ``charlie_work.workflow`` module-level definitions ``CommandResult``
(class), ``_build_attention_digest``, ``_clear_foreign_issue_ref_marker``,
``_should_reprobe_foreign_marker``,
``_touch_foreign_issue_ref_marker`` (free functions); and Tier-D names patched
on ``charlie_work.workflow`` by the suite:
``_detect_and_handle_stalled_sessions``,
``emit_digest``,
``linked_issue_number``, ``load_state_locked``, ``utc_now``. All other free
names are imported directly from their defining module (a three-form,
six-alias patch census confirms no test patches any of them on
``charlie_work.workflow``); note ``_detect_stalled_sessions`` (log-mtime stall
detector, unpatched) is the decoy sibling of the ``_wf.``-rebound
``_detect_and_handle_stalled_sessions`` and is imported directly.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.dead_worker_sweep.effects_sessions import _detect_stalled_sessions
from charlie_work.escalation import _stale_template_warning_suppressed
from charlie_work.fleet_ownership import NOT_FLEET_OWNED_REASON, pr_fleet_owned
from charlie_work.loop_outcome import loop_pass_outcome
from charlie_work.github import (
    GitHub,
    GitHubError,
    GitHubNotFoundError,
    is_transient_repo_resolution_failure,
)
from charlie_work.instrumentation import log_event
from charlie_work.merge_path.queue_skip import merge_ready_unless_queued
from charlie_work.mergequeue_stall import alarm_best_effort
from charlie_work.notify import AttentionDigest, AttentionEntry
from charlie_work.packet_currency import packet_body_current_for_skip
from charlie_work.priority_reserve import critical_fresh_reserve
from charlie_work.pass_deadline import (
    PassDeadline,
    PassDeadlineExceeded,
    run_deadline_guarded_maintenance,
)
from charlie_work.budget_gates import budget_gate_for
from charlie_work.review_decision import review_decision


def _loop_body(
    self,
    limit: int | None,
    *,
    merge: bool | None,
    now: datetime | None = None,
    deadline_exceeded: Callable[[], bool] | None = None,
) -> CommandResult:
    # Every pass must observe a fresh GitHub snapshot. The list cache
    # dedupes calls within one pass, but a long-running supervisor
    # (charlie fleet supervise) reuses this app -- and therefore one
    # GitHub instance -- across many passes; without this, issues filed
    # or PRs opened after the first pass stay invisible until the daemon
    # restarts (observed live: intake frozen at a stale issue set for the
    # daemon's entire lifetime).
    self.gh.invalidate_list_cache()
    # Issue #1833: the gh circuit breaker is per-instance state, same
    # lifetime problem as the list cache above -- a long-running supervisor
    # reuses one GitHub instance across many passes, so a breaker tripped by
    # one pass's network blip must not permanently fail-fast every later
    # pass. Kept off the GitHubLike protocol surface (mirrors
    # validate_field_lists()'s precedent just below in OrchestratorApp
    # construction) so adding it costs zero edits to every FakeGitHub test
    # double.
    if isinstance(self.gh, GitHub):
        self.gh.reset_circuit_breaker()

    # Issue #1948: cooperative in-pass deadline. ``deadline_exceeded`` is
    # fleet_loop's pass-budget predicate, threaded through loop()/
    # _loop_impl by _run_fleet_repo_lane (which also arms it on this
    # app's GitHub client so gh.run() aborts retry chains mid-call by
    # raising PassDeadlineExceeded). The full wiring policy -- what is
    # guarded, what stays unconditional, and the deferred-marking rule --
    # lives in charlie_work.pass_deadline's module docstring.
    deadline = PassDeadline(deadline_exceeded, CommandResult, budget_gate=budget_gate_for(self))
    early = deadline.preflight("loop pass deferred: in-pass deadline already reached")
    if early is not None:
        return early
    sessions_dir = self._layout.sessions_dir
    # Issue #646: the worker census now logs from inside dispatch() itself
    # (the one chokepoint every dispatch path funnels through, including
    # standalone `work`/`fleet work` which never reach this method) --
    # see dispatch()'s docstring. Not re-logged here to avoid a duplicate
    # census line within the same pass.
    # Unconditional sweep: reap stalled/orphaned sessions even when this pass
    # has zero ready/rework candidates and never reaches dispatch()'s reaper call.
    # The result is handed down to dispatch_rework()/dispatch() below so the
    # sweep runs exactly once per pass — it is the sole writer of Signal-1's
    # inconclusive-probe deferral counter, and re-running it inside each
    # dispatch lane advanced the counter up to 3x per pass, collapsing the
    # max_inconclusive_probe_deferrals "N passes of grace" into a single pass
    # (issue #343 Finding 2).
    # now=now (issue #828): forward this pass's clock so the reaper's
    # rate-limit-defer classification shares one sample with the other
    # cadence-gated lanes below instead of re-sampling independently.
    loop_stalled_entries = _wf._detect_and_handle_stalled_sessions(
        sessions_dir,
        self.paths.state_file,
        self.config,
        write_gate=self.write_gate,
        now=now,
    )
    intake = deadline.phase("intake", self.intake)
    # One wave budget, resolved once, shared by both lanes: rework first -- minus the slots
    # held for ready priority:critical fresh issues (#2917) -- then fresh fills the remainder
    effective_limit = limit if limit is not None else self.config.dispatch.default_limit

    # Apply global concurrency governor cap to the total wave budget
    gov = self._apply_concurrency_governor(effective_limit)
    effective_limit = gov.dispatch_limit

    # Issue #1948: the deadline-guarded maintenance lane (dead-session
    # classification, quota probe, drift reconcile, superseded-CI reclaim,
    # mechanical de-escalation, orphan process/worker sweeps) -- extracted
    # to pass_deadline.run_deadline_guarded_maintenance to hold this file
    # under its size mark; the per-step comments moved with it.
    reaped = run_deadline_guarded_maintenance(deadline, self, now=now)

    # Detect stalled sessions for notification (read-only, stateful via _build_attention_digest)
    stalled_entries = _detect_stalled_sessions(sessions_dir, self.config)
    health_transitions: dict[int, dict[str, Any]] = {}
    for entry in stalled_entries:
        health_transitions[entry["issue"]] = {
            "adapter_kind": "unknown",  # Will be filled by #165's full supervisor
            "health": entry.get("health", "STALLED"),
            "last_log_line": None,
            "pid": entry.get("pid"),
            "terminal_tool": entry.get("terminal_tool"),
            "terminal_reason": entry.get("terminal_reason"),
        }

    # Issue #706: feed reaped dead-session transitions into the notify
    # digest. ``_detect_stalled_sessions`` is gated on
    # ``watchdog.enabled`` (it returns ``[]`` immediately when watchdog is
    # off), so a deployment that disables watchdog -- e.g. to work around
    # a shim log-mtime blindness, as a sibling repo does -- gets zero stalled
    # entries and the notify sink never fires, even though dead workers
    # ARE reaped by ``_classify_dead_sessions_and_update_throttle_state``
    # above (which is NOT watchdog-gated; see issue #1122). Without this,
    # an operator monitoring ``notify/digest.jsonl`` gets zero signal
    # silently -- the exact symptom in #706. ``setdefault`` preserves any
    # stalled transition already recorded for the same issue (the stall
    # lane's post-mortem terminal_tool/terminal_reason are richer than the
    # reaped entry's failure_kind); in practice the two are mutually
    # exclusive (a session is either alive-stalled or dead-reaped, not
    # both), so this only fills in for sessions the watchdog-gated
    # read-only detection skipped.
    for reaped_entry in reaped:
        reaped_issue = reaped_entry.get("issue_number")
        if reaped_issue is None:
            continue
        health_transitions.setdefault(
            reaped_issue,
            {
                "adapter_kind": reaped_entry.get("adapter_kind", "unknown"),
                "health": "DEAD",
                "last_log_line": None,
                "pid": reaped_entry.get("pid"),
                "terminal_tool": None,
                "terminal_reason": reaped_entry.get("failure_kind"),
            },
        )

    # Emit notification digest if there are health transitions
    if health_transitions and self.config.notify.enabled:
        digest = _wf._build_attention_digest(
            self.paths.state_file,
            health_transitions,
            repo=self.repo_root.name,
        )
        if digest:
            _wf.emit_digest(self._layout.notify, digest)

    dispatch_rework = deadline.phase(
        "dispatch_rework",
        lambda: self.dispatch_rework(
            effective_limit - critical_fresh_reserve(self, effective_limit),
            stalled_entries=loop_stalled_entries,
        ),
    )
    rework_count = dispatch_rework.data.get("selected_count", 0)
    fresh_limit = max(0, gov.fresh_wave_limit - rework_count)
    dispatch = deadline.phase(
        "dispatch",
        lambda: self.dispatch(fresh_limit, stalled_entries=loop_stalled_entries),
    )

    # Issue #370: launch reviewers for queued PRs. This runs after worker
    # dispatch so a completed worker's review packet can be picked up by the
    # same loop pass only if the reviewer finishes immediately (tests); in
    # production the per-PR merge lane below fires on the next poll.
    # `now` (issue #822/#828) is this pass's injectable clock, threaded
    # through so dispatch_reviews's is_claim_stale checks share the same
    # instant as the rest of this pass instead of resampling.
    dispatch_reviews = deadline.phase("dispatch_reviews", lambda: self.dispatch_reviews(now=now))

    # Issue #1844: the local (no-remote) review/merge lane. On a
    # ``LocalFileGitHub`` backend every remote stage in this pass is a no-op
    # (``pr_list`` is empty, no PRs to iterate), so without this hook a
    # finished worker would park at ``agent:review-ready`` forever. The lane
    # adopts parked branches into review records, launches reviewers on the
    # branch diff, runs the base-merge + full-suite + merge gate, and
    # re-dispatches rework -- the whole worker->merge lifecycle with no
    # operator gate. It is itself a no-op on a remote backend.
    # ``limit`` is the pre-governor dispatch budget: an explicit 0 (drain)
    # suspends the rework launch -- see the ``_local_lane`` docstring (#1716).
    local_lane_result = deadline.phase(
        "local_lane", lambda: self._local_lane(now=now, limit=limit)
    )

    # Issue #1967: drain the local backend's patch-equivalence
    # satisfactions -- collected on the client by this pass's
    # ``are_issues_open`` calls (intake's cycle scan, dispatch's prefetch
    # and per-issue blocker gates) -- into once-per-issue events. A no-op
    # on the remote backend.
    self._drain_local_blocker_patch_equiv()

    reviews: list[dict[str, Any]] = []
    merges: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    # Issue #502: post-merge tripwire. Detect any merged worker PR that was
    # not approved by the orchestrator's adversarial review gate.
    #
    # Reuse the merged PR list already fetched by dispatch() to avoid a
    # redundant fetch per loop pass. dispatch() returns an empty list (not
    # the fetched merged PRs) when there are no ready issues, so coerce an
    # empty reuse list back to None — the tripwire must then fetch its own
    # list to stay armed even when the queue is idle (a worker self-merge can
    # land regardless of whether issues are ready).
    #
    # Deliberate trade-off: because empty-means-unknown is indistinguishable
    # from empty-means-no-merged-PRs, an idle queue costs one extra
    # merged_pr_list() call per pass. That is a paginated REST fetch, not a
    # GraphQL check-run walk (merged_pr_list is REST-only by construction —
    # issue #361), so the cost is bounded and does not risk the gateway 502s
    # that motivated #361. Staying armed while idle is worth it: the whole
    # point of the tripwire is to catch merges the orchestrator did not
    # perform, which are exactly the ones that can happen on a quiet pass.
    # Replacing this with an explicit "not fetched" sentinel threaded out of
    # dispatch() would remove the extra call; that is tracked in #446 with
    # the rest of the per-pass fetch consolidation, and is deliberately not
    # done here to keep this security fix narrow.
    merged_prs_for_tripwire: list[dict[str, Any]] | None = dispatch.data.get("merged_prs")
    if not merged_prs_for_tripwire:
        merged_prs_for_tripwire = None
    # Issue #1948: past the budget the tripwire's own merged_pr_list fetch
    # (and any per-candidate lookups) must not start -- the check stands
    # down for this pass and re-arms on the next one.
    for unauthorized in deadline.call(
        lambda: self._detect_unauthorized_merges(merged_prs_for_tripwire), ()
    ):
        reviewed_sha = unauthorized.get("reviewed_head_sha")
        live_sha = unauthorized.get("live_head_sha")
        if (
            unauthorized["decision"] == "approved"
            and reviewed_sha is not None
            and live_sha is not None
            and reviewed_sha != live_sha
        ):
            reason = f"approved for head {reviewed_sha!r} but merged head is {live_sha!r}"
        else:
            reason = f"without an approved review decision (decision={unauthorized['decision']!r})"
        errors.append(
            {
                "pr": unauthorized["pr"],
                "issue": unauthorized["issue"],
                "error": (
                    f"PR #{unauthorized['pr']} ({unauthorized['head']}) is MERGED "
                    f"{reason}; possible worker self-merge"
                ),
            }
        )

    foreign_transitions: dict[int, dict[str, Any]] = {}
    open_tracked_prs = 0
    skipped_reviews = 0
    parked_prs: list[int] = []
    # Issue #1948: the last fetch-gated boundary before the per-PR scan --
    # once the budget is spent the scan runs on an empty list rather than
    # starting a new review/merge round on the tail end of a dead budget.
    prs = _wf.host_local_prs(self, deadline.call(self.gh.pr_list, []))
    # Snapshot for foreign-PR markers only: markers change at most once
    # per PR, so a single point-in-time read at loop start is sufficient.
    state_snapshot = _wf.load_state_locked(self.paths.state_file)
    merge_train_head = (
        deadline.call(lambda: self._merge_train_head(prs), None)
        if self.config.auto_merge.update_branch_strategy == "front_of_train"
        else None
    )
    # Issue #1229: validate branch-name-derived issue numbers against the
    # actual open-issue set so a stale branch name (e.g. agent/issue-709-…
    # left over from a merged PR #709, reused by an unrelated issue-less
    # PR) cannot bind the PR to a non-existent or closed issue and corrupt
    # state["issues"][<n>] with an unrelated rework episode.
    branch_validator = self._make_branch_issue_validator()
    fir_confirm_passes = self.config.review.foreign_issue_ref_confirm_passes
    fir_reprobe_hours = self.config.review.foreign_issue_ref_reprobe_hours
    loop_now = now or self.host.clock.now()
    # Issue #1766: collected here and recorded once, after this loop, via
    # `_record_unlinked_pr_skips` -- see that method's docstring for why a
    # per-PR call site at the point of `continue` below could abort every
    # other PR's review/merge work in the same pass on lock contention.
    unlinked_pr_entries: list[tuple[dict[str, Any], int]] = []
    unlinked_pr_reasons: dict[int, str] = {}  # #2763: PR number -> non-default skip reason
    # Issue #1781: the complement of unlinked_pr_entries -- every PR that DID
    # resolve an issue number this pass, mapped to that issue number --
    # so `_record_unlinked_pr_skips` can evict standing `unlinked_pr_notice`
    # markers whose PR is no longer issue-less (the falling edge).
    linked_prs: dict[int, int] = {}
    # Merge-ready for one PR, skipping a queued PR whose hand-off still holds (#2440).
    merge_queued_aware = partial(
        merge_ready_unless_queued,
        self,
        merge=merge,
        merge_train_head=merge_train_head,
        errors=errors,
        merges=merges,
    )
    for pr in prs:
        # Issue #1948: stop the review/merge scan at the first PR after the
        # budget is spent -- the remaining PRs defer to the next pass
        # untouched rather than each accumulating its own gh call sequence.
        if deadline.now():
            break
        issue_number = _wf.linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if issue_number is None:
            # Previously a bare `continue` with zero instrumentation -- no
            # event, no operator signal, so a PR with no resolvable linked
            # issue (e.g. Dependabot's own branch/body convention) could rot
            # unreviewed indefinitely with nothing in events.db to show for
            # it. Edge-triggered: fires once on first sight and again only
            # when the PR's material state changes -- see
            # `_record_unlinked_pr_skips`'s docstring.
            unlinked_pr_entries.append((pr, int(pr["number"])))
            continue
        pr_number = int(pr["number"])
        if not pr_fleet_owned(self.gh, self.config, pr, issue_number, state_snapshot):
            # Issue #2763: names an issue the fleet never dispatched (see
            # fleet_ownership.py): visibility path with its own `reason`, and
            # deliberately NOT in `linked_prs` (that map evicts unlinked markers).
            unlinked_pr_entries.append((pr, pr_number))
            unlinked_pr_reasons[pr_number] = NOT_FLEET_OWNED_REASON
            continue
        linked_prs[pr_number] = issue_number
        parked = (state_snapshot["prs"].get(str(pr_number)) or {}).get("foreign_issue_ref") or {}
        if parked.get("issue") == issue_number:
            # Issue #1132: a marker is only "confirmed" (skip all per-PR
            # work) once confirmations reach the configured threshold.
            # Legacy markers without a ``confirmations`` field are treated
            # as confirmed so existing parks are not re-processed.
            confirmations = parked.get("confirmations")
            confirmed = confirmations is None or confirmations >= fir_confirm_passes
            if confirmed:
                # Issue #1132: bounded self-heal. Re-probe parked markers
                # on a slow cadence; if the issue now resolves, clear the
                # marker and resume per-PR processing instead of skipping.
                # A wrong park (e.g. from a transient failure that slipped
                # past classification) costs hours, not forever.
                if _wf._should_reprobe_foreign_marker(parked, loop_now, fir_reprobe_hours):
                    try:
                        self.gh.issue_view(issue_number)
                        # Issue now resolves — clear marker, emit event,
                        # and fall through to the try block.
                        _wf._clear_foreign_issue_ref_marker(self.paths.state_file, pr_number)
                        log_event(
                            self.paths.state_file,
                            "foreign_issue_ref_cleared",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "reason": "re-probe resolved; marker cleared",
                            },
                            repo=self.repo_root.name,
                        )
                        # Fall through to per-PR processing below; the
                        # marker has been cleared so the try block runs.
                    except GitHubNotFoundError as exc:
                        # Issue #1132: ``GitHubNotFoundError`` conflates a
                        # permanent issue-level 404 with a transient
                        # repository-level resolution failure (same
                        # conflation the main per-PR park decision above
                        # guards against). A transient repo-resolution
                        # failure during reprobe is NOT evidence the issue
                        # is absent — leave the marker AND the re-probe
                        # clock untouched so the next cadence window retries
                        # from the same anchor, matching the
                        # ``GitHubError`` handler below. Only a permanent
                        # issue-level 404 resets the re-probe clock.
                        if is_transient_repo_resolution_failure(str(exc)):
                            parked_prs.append(pr_number)
                            continue
                        # Still genuinely not found — reset the re-probe
                        # clock so the next check is gated from now.
                        _wf._touch_foreign_issue_ref_marker(
                            self.paths.state_file, pr_number, issue_number
                        )
                        parked_prs.append(pr_number)
                        continue
                    except PassDeadlineExceeded:
                        # Issue #1948: budget spent mid-reprobe -- latch it
                        # and stop the scan entirely. A refusal is NOT a
                        # GitHub failure, so the marker and the re-probe
                        # clock stay untouched (same leave-it-alone rule
                        # as the transient handler below).
                        deadline.trip()
                        break
                    except GitHubError:
                        # Transient failure during re-probe — leave the
                        # marker in place; the next cadence window will
                        # retry. Do not clear or touch the clock: a
                        # transient failure is not evidence the issue is
                        # absent, nor evidence it is present.
                        parked_prs.append(pr_number)
                        continue
                else:
                    # Foreign/unlinked PR: its claimed issue does not
                    # exist in this repo (e.g. opened against the wrong
                    # fleet repo). Skip all per-PR work with zero GitHub
                    # calls until the marker is cleared or the PR's
                    # linked-issue ref changes.
                    parked_prs.append(pr_number)
                    continue
            # Not yet confirmed — fall through to the try block for
            # another confirmation pass. The PR is still tracked.
        # Count every PR with a resolvable linked issue (includes skipped ones)
        open_tracked_prs += 1
        is_merge_head = merge_train_head is None or pr_number == merge_train_head
        # Per-PR isolation: one PR's merge conflict or gh failure must not
        # abort review/merge of every remaining PR in the batch.
        try:
            # Idempotence: if the PR already has an approved decision in
            # state and isn't in a rework/blocked state, skip the expensive
            # review() pass (packet regeneration + label transitions) and
            # go straight to merge_ready. This prevents a second loop() pass
            # from rewriting the review packet or re-firing labels for a PR
            # that's simply waiting on pending checks.
            state = _wf.load_state_locked(self.paths.state_file)
            pr_state = state["prs"].get(str(pr_number), {})
            alarm_best_effort(self, pr, pr_state)  # #2441: never aborts the pass
            pr_dir_for_decision = self.paths.prs / f"pr-{pr_number}"
            live_head_sha = pr.get("headRefOid")
            # Issue #1362 Stage 1 (#1340 regression): the FILE is
            # authoritative for the decision itself -- state.json's
            # ``decision`` can lag a concurrent void/record_review (the
            # #1340 shape: state still says "approved" at an old head
            # while the file has already been reset to "pending").
            # ``status`` is a distinct workflow-state field, not one of
            # the three decision stores, so it still reads pr_state.
            resolved_decision = review_decision(pr_dir_for_decision, None, live_head_sha)
            # Issue #1362 Stage 3: state.json's decision fields are a
            # declared cache of the file, refreshed here at the start of
            # this PR's evaluation so any OTHER reader of ``state["prs"]``
            # later in this same pass (merge_ready, janitor, the reap
            # sweep, ...) sees a current decision/reviewed_head_sha/
            # decision_path without waiting for one of the four writer-
            # adjacent mirrors. Never touches ``status`` (checked just
            # below), so the already-loaded ``pr_state`` stays valid.
            self._refresh_pr_decision_cache(
                pr_number,
                resolved_decision,
                pr_dir_for_decision / "review-decision.json",
            )
            already_approved = resolved_decision.decision == "approved" and pr_state.get(
                "status"
            ) not in ("request_changes", "escalated", "blocked")
            if already_approved:
                # ``resolved_decision.stale`` already encodes exactly the
                # reviewed-head-vs-live-head comparison ``head_matches``
                # used to hand-roll.
                head_matches = not resolved_decision.stale
                if head_matches and is_merge_head:
                    merge_queued_aware(pr, pr_state, issue_number)
                elif not head_matches:
                    review = self.review(pr_number)
                    if self._record_review_or_error(review, errors, reviews):
                        continue
                    post_review_decision = review_decision(
                        pr_dir_for_decision, None, pr.get("headRefOid")
                    )
                    if (
                        post_review_decision.decision == "approved"
                        and not post_review_decision.stale
                        and is_merge_head
                    ):
                        merge_queued_aware(pr, pr_state, issue_number)
            else:
                # Same-head packet skip: if we already have a review packet
                # for this exact head SHA and no decision has been recorded
                # yet, skip regenerating the packet. This prevents repeated
                # supervised passes from re-firing review_started transitions
                # and regenerating packets every poll cycle while the operator
                # is still reading. The packet remains current; verdict file
                # appearance triggers a delta → the merge lane fires normally.
                #
                # Issue #592: the prompt template is as load-bearing an
                # input to the packet as the head SHA. A template edit
                # must reach static-head PRs, otherwise reviewers keep
                # receiving a packet rendered from the old template and
                # fail identically until they escalate. Treat a digest
                # mismatch as staleness alongside a head mismatch. A
                # missing digest is a legacy packet (pre-#592); treat it
                # as current so the upgrade does not force a one-time
                # fleet-wide regeneration burst -- packets rendered after
                # this fix always carry the digest.
                live_head_sha = pr.get("headRefOid")
                packet_head_sha = self._read_packet_head_oid(pr_number)
                head_current = (
                    live_head_sha is not None
                    and packet_head_sha is not None
                    and live_head_sha == packet_head_sha
                )
                current_template_sha = self._review_template_sha()
                packet_template_sha = self._read_packet_template_sha(pr_number)
                template_current = packet_template_sha is None or (
                    packet_template_sha == current_template_sha
                )
                # #1983 drifted request_changes / #2826 applied body: the packet needs the live body.
                body_current = packet_body_current_for_skip(
                    self, state, pr_number, pr, resolved_decision
                )
                if head_current and template_current and body_current:
                    # Packet is current — skip regenerating it. The
                    # already_approved branch above is evaluated earlier
                    # in this same pass and may not see a decision file an
                    # operator wrote after that check ran, so the verdict
                    # would otherwise stay invisible until the head moves.
                    # Re-check the decision file here and proceed to merge
                    # on approval, same as the decided path.
                    skipped_reviews += 1
                    packet_skip_decision = review_decision(
                        pr_dir_for_decision, None, pr.get("headRefOid")
                    )
                    if (
                        packet_skip_decision.decision == "approved"
                        and not packet_skip_decision.stale
                        and is_merge_head
                    ):
                        merge_queued_aware(pr, pr_state, issue_number)
                else:
                    issue_state = (
                        state.get("issues", {}).get(str(issue_number), {})
                        if issue_number is not None
                        else None
                    )
                    # Issues #1338/#1894: suppress the WARNING while the
                    # record is escalated, sink-parked, or janitor-blocked on
                    # unreported required checks -- the per-arm rationale
                    # (and why review() must still run every pass) lives on
                    # _stale_template_warning_suppressed in escalation.py.
                    stale_warning_suppressed = _stale_template_warning_suppressed(
                        pr_state, issue_state
                    )
                    # Emit a distinct event when regeneration fires
                    # because the template changed while the head stayed
                    # put, so a fleet-wide template edit is visible as a
                    # burst rather than unexplained review churn.
                    if head_current and not template_current and not stale_warning_suppressed:
                        log_event(
                            self.paths.state_file,
                            "review_packet_template_stale",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "packet_template_sha": packet_template_sha,
                                "current_template_sha": current_template_sha,
                            },
                            repo=self.repo_root.name,
                        )
                    review = self.review(pr_number)
                    if self._record_review_or_error(review, errors, reviews):
                        continue
                    decision = self._review_decision(pr_number)
                    if decision.get("decision") == "approved" and is_merge_head:
                        merge_queued_aware(pr, pr_state, issue_number)
        except PassDeadlineExceeded:
            # Issue #1948: budget spent mid-item -- latch it and stop the
            # scan. A refusal is NOT a GitHub failure: no github_error
            # event, no errors[] entry, no misclassified pass failure --
            # the deadline marker below is the only trace it leaves.
            deadline.trip()
            break
        except GitHubNotFoundError as exc:
            # Issue #1132: ``GitHubNotFoundError`` conflates a permanent
            # issue-level 404 ("Could not resolve to a Issue") with a
            # transient repository-level resolution failure ("Could not
            # resolve to a Repository"). The latter is transient — the
            # orchestrator just successfully listed PRs from this repo
            # (``pr_list`` at loop start), so the repo *did* resolve
            # moments ago. Route transient repo-resolution failures to
            # the retry path (same as ``GitHubError``) instead of parking
            # durably, which would wedge the PR forever with no self-heal.
            if is_transient_repo_resolution_failure(str(exc)):
                log_event(
                    self.paths.state_file,
                    "github_error",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "error": str(exc),
                        "transient_repo_resolution": True,
                    },
                    repo=self.repo_root.name,
                )
                errors.append({"pr": pr_number, "error": str(exc)})
            else:
                # Permanent: the PR's claimed issue (or another object it
                # references) does not exist in this repo. Park it durably
                # and alert once instead of failing the pass every 5
                # minutes forever — retrying can never succeed. Issue
                # #1132: parking now requires ``confirm_passes``
                # consecutive not-founds before the marker is confirmed,
                # so a transient window that produces an issue-level 404
                # shape (rare but possible) still clears before 2 passes.
                log_event(
                    self.paths.state_file,
                    # event-consumer: audit-only -- handled inline via _mark_foreign_issue_ref
                    # below (parked durably, alerted once); no separate downstream consumer needed
                    "github_not_found_error",
                    {"pr_number": pr_number, "issue_number": issue_number, "error": str(exc)},
                    repo=self.repo_root.name,
                )
                if self._mark_foreign_issue_ref(pr_number, issue_number, str(exc)):
                    foreign_transitions[pr_number] = {
                        "adapter_kind": "unknown",
                        "health": "FOREIGN_ISSUE_REF",
                        "last_log_line": str(exc),
                        "terminal_reason": (
                            f"linked issue #{issue_number} not found in this repo; "
                            f"PR #{pr_number} parked until the marker is cleared"
                        ),
                    }
        except GitHubError as exc:
            log_event(
                self.paths.state_file,
                "github_error",
                {"pr_number": pr_number, "issue_number": issue_number, "error": str(exc)},
                repo=self.repo_root.name,
            )
            errors.append({"pr": pr_number, "error": str(exc)})
    # Issue #1766: recorded once for the whole batch, after every PR above
    # has already had its real review/merge work attempted -- see
    # `_record_unlinked_pr_skips`'s docstring for why a per-PR call site
    # ahead of this loop could abort that work on lock contention. The
    # `linked_prs` complement (issue #1781) lets the same call evict stale
    # `unlinked_pr_notice` markers for PRs that resolved an issue this pass.
    self._record_unlinked_pr_skips(
        unlinked_pr_entries,
        now=loop_now,
        linked_prs=linked_prs,
        reasons=unlinked_pr_reasons,
    )
    self._flush_pass_tracker_writes()  # issue #2434: pass-end tracker flush (no-op off local backend)
    warnings: list[str] = []
    merge_alert_transitions: dict[int, dict[str, Any]] = {}
    for merge_entry in merges:
        warning = merge_entry.get("merge_attempt_warning")
        if warning:
            warnings.append(warning)
        if merge_entry.get("merge_attempt_alarm") and merge_entry.get("issue") is not None:
            issue = merge_entry["issue"]
            merge_alert_transitions[issue] = {
                "adapter_kind": "unknown",
                "health": "MERGE_BLOCKED",
                "last_log_line": None,
                "pid": None,
                "terminal_tool": None,
                "terminal_reason": warning,
            }

    # Emit a merge-lane alert digest when a PR crosses the threshold.
    if merge_alert_transitions and self.config.notify.enabled:
        digest = _wf._build_attention_digest(
            self.paths.state_file,
            merge_alert_transitions,
            repo=self.repo_root.name,
            state_field="merge_alert",
        )
        if digest:
            _wf.emit_digest(self._layout.notify, digest)

    # One-shot alert for newly parked foreign PRs. Dedupe comes from the
    # durable state marker (_mark_foreign_issue_ref returns True exactly
    # once per (pr, issue) pair), so this digest is built directly rather
    # than through the per-issue health-baseline machinery.
    if foreign_transitions and self.config.notify.enabled:
        _wf.emit_digest(
            self._layout.notify,
            AttentionDigest(
                generated_at=_wf.utc_now(),
                repo=self.repo_root.name,
                transitions=tuple(
                    AttentionEntry(
                        issue_number=pr_num,
                        adapter_kind=t["adapter_kind"],
                        health=t["health"],
                        previous_health=None,
                        last_log_line=t["last_log_line"],
                        pid=None,
                        terminal_tool=None,
                        terminal_reason=t["terminal_reason"],
                    )
                    for pr_num, t in foreign_transitions.items()
                ),
            ),
        )

    ok, message = loop_pass_outcome(
        intake, dispatch, dispatch_rework, dispatch_reviews, local_lane_result, errors
    )
    data = {
        "intake": intake.data,
        "dispatch": dispatch.data,
        "dispatch_rework": dispatch_rework.data,
        "dispatch_reviews": dispatch_reviews.data,
        "local_lane": local_lane_result.data,
        "reviews": reviews,
        "merges": merges,
        "errors": errors,
        "warnings": warnings,
        "open_tracked_prs": open_tracked_prs,
        "skipped_reviews": skipped_reviews,
        "reaped": reaped,
        # Issue #1132: parked PRs were previously invisible — the
        # early-continue emitted zero events, so "PR untouched for days"
        # was unattributable from events.db. Surface the count and PR
        # numbers in loop_completed so a parked PR is diagnosable.
        "parked_prs": parked_prs,
    }
    # Propagate concurrency info from dispatch results
    if gov.any_term_enabled:
        data.update(gov.report_fields())
    # Prefer the dispatch-scoped governor values (they reflect sidecars
    # written by this pass and the most accurate fleet-wide live count).
    for lane in ("dispatch", "dispatch_rework"):
        for key in (
            "concurrency_limit",
            "live_session_count",
            "available_slots",
            "fleet_concurrency_limit",
            "fleet_live_session_count",
            "open_pr_count",
            "open_pr_max",
        ):
            if key in data[lane]:
                data[key] = data[lane][key]
    # Cadence-gated merged-PR worktree reclamation (issue #636). Runs at
    # the END of the pass so the per-candidate `gh pr view` fan-out never
    # contends with the dispatch/review/merge lanes for state_lock or
    # GitHub quota during the critical window. Gated by
    # worktree_reclamation.interval_minutes, so it fires at most once per
    # interval regardless of poll frequency or backlog size. `now`
    # (issue #828) is this pass's single injected clock -- see
    # `_loop_body`'s other cadence-gated calls above.
    # Issue #1948: skipped outright once the budget is spent -- its
    # per-candidate `gh pr view` fan-out is exactly the call sequence the
    # deadline exists to bound.
    reclamation = deadline.call(lambda: self._maybe_reclaim_worktrees(now=now), None)
    if reclamation is not None:
        data["worktrees_reclaimed"] = reclamation
    # Issue #1948: mark a pass the in-pass deadline cut short. Fleet collects
    # the key into ``deadline_partial_repo_keys`` -- distinct from a
    # never-started deferred repo and from a hard failure -- and the event
    # makes the cut attributable in events.db. See PassDeadline.finalize_pass
    # for why this is a fresh predicate evaluation, not the latch read.
    deferred_payload = deadline.finalize_pass(data)
    if deferred_payload is not None:
        message += " (partial: in-pass deadline reached)"
        # write-gate-exempt(issue=1948): sibling raw log_event calls in _loop_body
        log_event(
            self.paths.state_file,
            "loop_pass_deadline_deferred",
            deferred_payload,
            repo=self.repo_root.name,
        )
    return CommandResult(ok, message, data)
