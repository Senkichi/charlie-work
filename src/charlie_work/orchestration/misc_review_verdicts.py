"""Review-verdict reaping delegate moved out of ``OrchestratorApp``.

Track 2 Phase B, L03 batch 3 (design doc
``docs/design/2026-09-04-orchestratorapp-mikado-graph-and-delegation-plan.md``,
Sections 3.1/3.2). Body relocated verbatim from ``charlie_work.workflow``;
``workflow_delegation._install_delegates`` re-attaches the top-level ``def``
unwrapped onto ``OrchestratorApp``.

Two Tier D names -- ``state_lock`` and ``remove_review_checkout`` -- are patched
on the ``charlie_work.workflow`` namespace by the suite, so the moved body
reaches them through ``_wf.`` to keep those seams landing. Every other free name
is imported directly from its defining module. The sibling calls
``self._comment_pr``, ``self._read_packet_head_oid`` and ``self.record_review``
stay ``self.`` calls (they resolve on the installed class).
"""

from __future__ import annotations

import charlie_work.workflow as _wf
from datetime import datetime
from pathlib import Path
from typing import Any

from charlie_work.adapter_fate_profile import profile_for
from charlie_work.claude_code import _events_path
from charlie_work.budget_gates import budget_deferral
from charlie_work.devin_review_resume import resume_exec_rejected_review
from charlie_work.harnesses import REVIEWER_ADAPTER_KINDS
from charlie_work.process_utils import find_worker_terminal_status
from charlie_work.review_deploy_interruption import (
    deploy_interrupted_review,
    self_deploy_state_path,
)
from charlie_work.stalled_review_reap import (
    _detect_and_handle_stalled_reviews,
    _reap_completed_review_checkouts,
    _reap_orphaned_review_checkouts,
)
from charlie_work.verdict_parsing import (
    REVIEW_MISS_TURN_LIMIT,
    _extract_review_session_summary,
    _parse_review_verdict_from_events,
    _parse_review_verdict_from_files,
    _parse_review_verdict_from_log,
    _reviewer_session_metrics,
)
from charlie_work.state import without_review_dispatch_claim
from charlie_work.worker import iter_workers
from charlie_work.worktree import review_checkout_kwargs


def _reap_review_verdicts(self, reviews_dir: Path) -> dict[str, Any]:
    """Record verdicts for dead reviewers whose sidecar log contains a valid
    fenced JSON verdict block.

    Iterates review sidecars for every review-capable harness (issue
    #1513: any ``adapter_kind`` in ``harnesses.REVIEWER_ADAPTER_KINDS`` --
    currently claude-code, devin ("devin-shell" harness), and api). For
    each reviewer that is no longer alive and still has a
    ``review_dispatch_dispatched`` claim, parse the log. If a valid
    verdict block is found, call ``record_review`` in-process with the
    packet head pinned as ``reviewed_head`` so the verdict is attributed
    to the diff the reviewer actually read. On success ``record_review``
    moves the PR to ``review_dispatch_completed``. If parsing fails or
    the verdict is malformed, the PR is left for
    ``_detect_and_handle_stalled_reviews`` to retry/backoff using the
    existing stale-claim path. Verdict extraction itself
    (``_parse_review_verdict_from_log``) is already generic (a plain
    fenced-JSON scan, falling back to a Claude-stream-json-specific
    decoder only on failure) -- this loop's own harness filter was the
    one place still hardcoded to claude-code.

    Returns a dict with ``recorded`` and ``missed`` verdict info lists for
    the dispatch result and the fleet attention digest.
    """

    # Helpers are nested, not module-level: every top-level def in an
    # orchestration module is installed onto OrchestratorApp by
    # workflow_delegation._install_delegates, so a module-level helper would
    # silently grow the class's conserved member surface (issue #2110).

    def _release_reap_claim(self, pr_number: int, claim_key: str) -> None:
        """Drop this sweep's claim when it took no terminal action (issue #2110).

        Without a verdict, summary or terminal record the next pass must retry, as
        it did before the claim existed. Only our own claim is cleared.
        """
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            ps = state["prs"].get(str(pr_number))
            if ps and ps.get("review_reaped_for") == claim_key:
                state["prs"][str(pr_number)] = {**ps, "review_reaped_for": None}
                # write-gate-exempt(issue=2110): same raw state write shape as the other review-reap sites in this module; no write_gate param.
                _wf.save_state(self.paths.state_file, state)

    def _reviewer_alive(reviews_dir: Path, pr_number: int) -> bool:
        """True when any review-capable sidecar for this PR names a live process."""
        return any(
            cur.issue_number == pr_number
            and cur.adapter_kind in REVIEWER_ADAPTER_KINDS
            and cur.is_alive()
            for cur in iter_workers(reviews_dir)
        )

    def _is_current_dead_session(reviews_dir: Path, w: Any) -> bool:
        """True when the sidecar on disk NOW is still ``w`` and its process is dead.

        ``w`` comes from an eager snapshot; a concurrent reaper may have resumed the
        session since (new pid / ``started_at``), in which case ``w`` is stale and
        must not be resumed, parsed or torn down (issue #2110).
        """
        for cur in iter_workers(reviews_dir):
            if (cur.adapter_kind, cur.issue_number, cur.pid, cur.started_at) == (
                w.adapter_kind,
                w.issue_number,
                w.pid,
                w.started_at,
            ):
                return not cur.is_alive()
        return False

    def _reap_dead_reviewer(
        self: Any,
        w: Any,
        pr_number: int,
        pr_state: dict[str, Any],
        reviews_dir: Path,
        recorded: list[dict[str, Any]],
        missed: list[dict[str, Any]],
    ) -> bool:
        """Process one claimed dead reviewer. True when a terminal action was taken.

        Terminal: the session was resumed, a miss summary was recorded, or
        ``record_review`` succeeded. False means the claim must be released so the
        next pass retries (issue #2110).
        """
        issue_number = pr_state.get("issue_number")
        verdict_source = "log"
        verdict = _parse_review_verdict_from_log(Path(w.log_path))
        if verdict is None:
            # Fallback: parse the structured events.jsonl. The plaintext log
            # may be truncated or the verdict block split across tee buffer
            # boundaries, but the stream-json events contain the assistant's
            # message text in discrete JSONL lines. mtime-gated to this
            # session: the file is per-PR, so it may be an earlier round's.
            events_path = _events_path(reviews_dir, pr_number, review=True)
            verdict_source = "events"
            verdict = _parse_review_verdict_from_events(events_path, started_at=w.started_at)
        if verdict is None:
            # Last resort (issue #566): the reviewer may have written its
            # verdict to a Markdown file it referenced in final output
            # instead of re-emitting the fenced block. mtime-gated to this
            # session's started_at so stale files never resurrect old
            # verdicts.
            file_hit = _parse_review_verdict_from_files(
                Path(w.log_path),
                self.paths.prs / f"pr-{pr_number}",
                w.started_at,
            )
            if file_hit is not None:
                verdict, file_source = file_hit
                verdict_source = f"file:{file_source}"
        if verdict is None and resume_exec_rejected_review(self, w, pr_number, reviews_dir):
            # Issue #2090: the session ended on a refused exec and was resumed
            # in place (same sidecar, same slot); nothing to record this pass.
            return True
        deployed_at = (
            deploy_interrupted_review(w.started_at, self_deploy_state_path())
            if verdict is None
            else None
        )
        if deployed_at is not None:
            # Issue #2103: a code-only self_deploy landed after this reviewer
            # started, so the daemon restarted under it. Not a miss: roll the
            # claim back and give the attempt back (the throttled path's
            # shape, stalled_review_reap) so the PR re-dispatches next pass.
            # The miss streak is deliberately untouched.
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                ps = state["prs"].get(str(pr_number), {})
                rolled_back = without_review_dispatch_claim(ps)
                attempts = int(ps.get("review_dispatch_attempt_count", 0))
                if attempts > 0:
                    rolled_back["review_dispatch_attempt_count"] = attempts - 1
                state["prs"][str(pr_number)] = rolled_back
                # write-gate-exempt(issue=2103): same raw state write shape as the other review-reap sites in this module; no write_gate param.
                state = _wf.append_event(
                    state,
                    "review_interrupted_by_deploy",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "pid": w.pid,
                        "started_at": w.started_at,
                        "deployed_at": deployed_at,
                    },
                    state_path=self.paths.state_file,
                )
                # write-gate-exempt(issue=2103): same raw state write shape as the other review-reap sites in this module; no write_gate param.
                _wf.save_state(self.paths.state_file, state)
            _wf.remove_review_checkout(
                self.repo_root,
                pr_number,
                reviews_dir=reviews_dir,
                **review_checkout_kwargs(
                    reviews_dir,
                    self._layout.review_checkouts,
                    self._layout.legacy_review_checkouts,
                ),
            )
            w.reap_sidecar(reviews_dir)
            return True
        if verdict is None:
            # No structured verdict found. Before discarding this reviewer's
            # work, check if it did substantial analysis (e.g. hit the
            # --max-turns limit) and post a summary PR comment so the work
            # is not silently lost. Only post once per dispatch lifecycle.
            pr_state_dict = pr_state
            # One-shot guard. ``review_miss_summary_posted`` covers every
            # miss reason; the legacy turn-limit key is still honoured so
            # PRs mid-lifecycle when this shipped don't get a second
            # comment.
            already_posted = pr_state_dict.get("review_miss_summary_posted") or pr_state_dict.get(
                "review_turn_limit_summary_posted"
            )
            if not already_posted:
                events_path = _events_path(reviews_dir, pr_number, review=True)
                max_turns = self.config.review_dispatch.review_max_turns
                # Issue #1354: read the reviewer's exit code from the
                # durable terminal-status record (written by
                # ``start_terminal_status_watcher`` in
                # ``launch_claude_worker`` and -- since #2052 --
                # ``launch_devin_session``) so the terminating-cause
                # extractor can fold it into the ``cause`` field of the
                # ``review_verdict_missed`` payload. The terminal-status
                # watcher is now started for review launches too (see
                # ``claude_code.launch_claude_worker``); for sessions
                # that died before that change landed, the record is
                # absent and ``exit_code`` stays ``None``, in which case
                # ``_extract_terminating_cause`` falls back to the
                # stream-json result event or the explicit
                # ``{"cause": "unknown"}`` sentinel.
                #
                # The reviewer's terminal-status file is written under
                # ``reviews_dir`` keyed by ``pr_number`` -- the review
                # launch site (``dispatch_reviews``) calls
                # ``launch_claude_worker(sessions_dir=reviews_dir,
                # issue_number=pr_number, review=True)``, and
                # ``start_terminal_status_watcher`` writes to
                # ``worker_terminal_status_path(sessions_dir,
                # issue_number, ...)``. Reading from the layout's default
                # sessions dir keyed by the linked issue number would
                # return the original coding worker's stale exit code,
                # not the reviewer's.
                terminal = find_worker_terminal_status(reviews_dir, pr_number)
                exit_code = terminal.get("exit_code") if terminal else None
                profile = profile_for(w.adapter_kind)
                harness_matcher = (
                    profile.harness_auth_evidence
                    if self.config.fleet.harness_auth_block_enabled and profile is not None
                    else None
                )
                outcome = _extract_review_session_summary(
                    events_path,
                    Path(w.log_path),
                    max_turns,
                    session_limit_markers=self.config.runtime.session_limit_markers,
                    throttle_error_markers=self.config.runtime.throttle_error_markers,
                    quota_error_markers=self.config.runtime.quota_error_markers,
                    exit_code=exit_code,
                    harness_auth_evidence=harness_matcher,
                )
                if outcome is not None:
                    try:
                        if pr_state_dict.get("local") and issue_number is not None:
                            # Issue #1844: no PR to comment on -- the issue is
                            # the operator-facing channel for a local record.
                            body_path = self.paths.prs / f"pr-{pr_number}" / "review-comment.md"
                            body_path.write_text(
                                f"{_wf.ORCHESTRATOR_COMMENT_MARKER}\n{outcome.text}",
                                encoding="utf-8",
                            )
                            self.gh.issue_comment(issue_number, body_path)
                        else:
                            self._comment_pr(pr_number, outcome.text)
                    except Exception:
                        pass
                    with _wf.state_lock(self.paths.state_file):
                        state = _wf.load_state(self.paths.state_file)
                        ps = state["prs"].get(str(pr_number), {})
                        # The turn-limit key means "this dispatch
                        # lifecycle's session did substantial work then
                        # died". The provider-throttle sweep reads it to
                        # deny a rollback (#583) and #584 counts it as a
                        # turn-limit death, so a session that never
                        # reached turn 1 must not set it -- that death is
                        # environmental and says nothing about this PR.
                        # Issue #1439: a turn-limit death increments the
                        # per-PR miss streak so the NEXT dispatch's cap
                        # escalates one step instead of relaunching with
                        # the identical flat budget. Non-turn-limit deaths
                        # (launch_failed, died_mid_session) do NOT
                        # increment -- those have disjoint remediations and
                        # counting them here would conflate a quota/launch
                        # outage with a genuine "reviewer ran out of
                        # navigation budget" signal.
                        _is_turn_limit_miss = outcome.reason == REVIEW_MISS_TURN_LIMIT
                        _prior_streak = int(ps.get("review_turn_limit_miss_streak", 0))
                        _new_streak = _prior_streak + 1 if _is_turn_limit_miss else _prior_streak
                        state["prs"][str(pr_number)] = {
                            **ps,
                            "review_miss_summary_posted": True,
                            "review_turn_limit_summary_posted": (outcome.did_substantial_work),
                            "review_turn_limit_miss_streak": _new_streak,
                        }
                        state = _wf.append_event(
                            state,
                            "review_verdict_missed",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "reason": outcome.reason,
                                "turn_count": outcome.turn_count,
                                "tool_call_count": outcome.tool_call_count,
                                # Issue #1354: the terminating-cause
                                # dict (exit code, stream-json result
                                # event fields, or ``{"cause": "unknown"}``
                                # when nothing could be captured). Always
                                # present so a downstream query can
                                # distinguish "no cause captured" from
                                # "cause field absent".
                                "cause": outcome.terminating_cause,
                                **(
                                    {"harness_auth_evidence": outcome.harness_auth_evidence}
                                    if outcome.harness_auth_evidence is not None
                                    else {}
                                ),
                                # Issue #1439: mirror the post-increment
                                # streak into the event so a downstream
                                # query can reconstruct the cap escalation
                                # history without a join back to state.
                                "turn_limit_miss_streak": _new_streak,
                            },
                            state_path=self.paths.state_file,
                        )
                        _wf.save_state(self.paths.state_file, state)
                    missed.append(
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "reason": outcome.reason,
                            "cause": outcome.terminating_cause,
                        }
                    )
                    # Issue #1354: release this dead reviewer's isolated
                    # review checkout in the SAME pass that detected the
                    # death, rather than waiting for
                    # ``_detect_and_handle_stalled_reviews``'s 5-minute
                    # stale-claim timeout. The reviewer is already dead
                    # (``w.is_alive()`` returned False at the top of this
                    # loop) and no verdict was found, so the checkout is
                    # pure overhead -- a detached-HEAD git worktree that
                    # holds no recoverable work. Releasing it here means
                    # the claim directory does not linger for a full
                    # stale-claim interval.
                    #
                    # The sidecar is deliberately NOT reaped here: the
                    # stalled-review sweep (which runs immediately after
                    # this function in ``dispatch_reviews``) reads the
                    # sidecar's log tail to classify provider-throttle
                    # signatures and arm fleet-wide backoff. Reaping the
                    # sidecar here would prevent that classification,
                    # silently disarming the quota-exhaustion backoff for
                    # a death that may have been caused by exactly that
                    # condition. The stalled sweep reaps the sidecar
                    # itself after classification (or on its next pass
                    # once the stale timeout elapses).
                    # Re-check liveness: a claim winner must never tear down a
                    # checkout whose session was resumed since the claim (#2110).
                    if not _reviewer_alive(reviews_dir, pr_number):
                        _wf.remove_review_checkout(
                            self.repo_root,
                            pr_number,
                            reviews_dir=reviews_dir,
                            **review_checkout_kwargs(
                                reviews_dir,
                                self._layout.review_checkouts,
                                self._layout.legacy_review_checkouts,
                            ),
                        )
                    return True
            return False

        packet_head_sha = self._read_packet_head_oid(pr_number)
        session_metrics = _reviewer_session_metrics(
            _events_path(reviews_dir, pr_number, review=True), verdict_source
        )
        # Issue #1844: a ``"local": True`` record has no GitHub PR backing, so
        # the verdict goes to ``record_local_review`` (same decision file,
        # same labels, same rework routing -- minus the ``pr_view``/external-
        # findings seams that need a remote). The explicit branch (not a
        # chosen-name indirection) keeps the literal ``.record_review(`` call
        # site visible to the verdict-provenance enforcement scanner.
        # Fold the review_effort experiment's arm/effort assignment (set
        # at claim time in dispatch_reviews) into session_metrics so the
        # record_review event alone is enough to split spend/quality by
        # arm, without a join back to the dispatch event.
        review_effort_arm = pr_state.get("review_effort_arm")
        review_effort_used = pr_state.get("review_effort_used")
        if review_effort_arm is not None or review_effort_used is not None:
            session_metrics = {
                **(session_metrics or {}),
                "review_effort_arm": review_effort_arm,
                "review_effort_used": review_effort_used,
            }
        if pr_state.get("local"):
            result = self.record_local_review(
                pr_number,
                verdict["decision"],
                summary=verdict["summary"],
                reviewed_head=packet_head_sha,
                required_changes=verdict["required_changes"],
                session_metrics=session_metrics,
                verdict_provenance="fresh_llm_review",
                # Issue #1340: thread the parser-level provenance into the
                # decision file so a later reader can distinguish a
                # log-extracted verdict (dead reviewer) from a clean
                # structured completion. ``verdict_source`` is the same value
                # already threaded into ``session_metrics`` above.
                verdict_source=verdict_source,
            )
        else:
            result = self.record_review(
                pr_number,
                verdict["decision"],
                summary=verdict["summary"],
                reviewed_head=packet_head_sha,
                required_changes=verdict["required_changes"],
                session_metrics=session_metrics,
                verdict_provenance="fresh_llm_review",
                verdict_source=verdict_source,
            )
        if result.ok:
            recorded.append(
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "decision": verdict["decision"],
                    "verdict_source": verdict_source,
                }
            )
        else:
            # Issue #2476: ``reason`` is the stable token record_review put on
            # its refusal (``pr_terminal_state``, ``head_moved_during_build``,
            # ...) so the rollup can bucket misses; the free-text message moves
            # to ``detail`` and stays available for diagnostics.
            detail = result.message or "record_review failed"
            data = getattr(result, "data", None)  # CommandResult.data; fakes may lack it
            reason = (data.get("reason") if isinstance(data, dict) else None) or (
                "record_review_refused"
            )
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                state = _wf.append_event(
                    state,
                    "review_verdict_missed",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "reason": reason,
                        "detail": detail,
                    },
                    state_path=self.paths.state_file,
                )
                _wf.save_state(self.paths.state_file, state)
            missed.append(
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "reason": reason,
                    "detail": detail,
                }
            )
        return bool(result.ok)

    recorded: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []

    for w in iter_workers(reviews_dir):
        if w.adapter_kind not in REVIEWER_ADAPTER_KINDS:
            continue
        if w.is_alive():
            continue

        pr_number = w.issue_number
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            pr_state = state["prs"].get(str(pr_number), {})
            if pr_state.get("review_dispatch_status") != "review_dispatch_dispatched":
                continue
            # Issue #2110: the loop pass and the fleet review lane both sweep
            # here. Claim this dead session in the SAME locked section as the
            # status check (compare-and-set), so exactly one caller parses,
            # resumes or records it. The key includes the sidecar's
            # ``started_at``, which a #2090 resume re-stamps, so the resumed
            # session's own death is a fresh claim; the resume count keeps two
            # resumes inside one clock second distinct.
            claim_key = (
                f"{pr_state.get('review_dispatched_at')}|{w.started_at}"
                f"|{pr_state.get('review_exec_resume_count') or 0}"
            )
            if pr_state.get("review_reaped_for") == claim_key:
                continue
            # ``w`` is an eager snapshot. Re-validate against the sidecar on
            # disk NOW, under the claim lock: a concurrent reaper may have
            # resumed this session since, and its resume bumps the count so
            # our key above would look fresh. A stale ``w`` must not be
            # resumed again or have its checkout torn down.
            if not _is_current_dead_session(reviews_dir, w):
                continue
            state["prs"][str(pr_number)] = {**pr_state, "review_reaped_for": claim_key}
            # write-gate-exempt(issue=2110): same raw state write shape as the other review-reap sites in this module; no write_gate param.
            _wf.save_state(self.paths.state_file, state)

        settled = False
        try:
            settled = _reap_dead_reviewer(
                self, w, pr_number, pr_state, reviews_dir, recorded, missed
            )
        finally:
            # No terminal action (nothing to record, or an exception such as
            # GitHubError / PassDeadlineExceeded out of record_review): drop
            # the claim so the next pass retries, as before the claim existed.
            if not settled:
                _release_reap_claim(self, pr_number, claim_key)

    return {"recorded": recorded, "missed": missed}


def _run_review_reap_sweeps(self, resolved_now: datetime) -> dict[str, Any]:
    """Run the review-claim reap block once, shared by ``dispatch_reviews``
    and the standalone ``reap_reviews`` operator command (issue #1874).

    This is the sweep sequence ``dispatch_reviews`` runs at the top of every
    pass, ahead of both the reviewer-quota gate and the
    ``review_dispatch.enabled`` gate (issues #868, #736): dead reviewers are
    reaped and stale claims freed even when no new reviewer can be launched,
    because disabling dispatch must not disable the cleanup a previously
    dispatched claim still needs.

    Extracted as a single helper so the standalone reap command cannot drift
    from the in-pass sweep set: both call sites run the identical five sweeps
    in the identical order.

    - ``_reap_review_verdicts``: record verdicts from dead reviewers' logs
      first, so the stalled sweep below only sees reviewers that produced no
      usable verdict (its ``decision_already_recorded`` skip, issue #734,
      then never fires for a PR this reconciliation just ingested).
    - ``_reconcile_stranded_verdicts``: ingest completed on-disk verdicts
      never recorded into state (issue #736).
    - ``_detect_and_handle_stalled_reviews``: free stale claims whose
      reviewer pid is dead (5-minute ``_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES``,
      not the 45-minute heartbeat anomaly threshold), tear down the isolated
      review checkout, reap the sidecar.
    - ``_reap_completed_review_checkouts`` / ``_reap_orphaned_review_checkouts``:
      release checkouts for recorded-verdict and merged/closed PRs.

    ``resolved_now`` is the pass's injectable clock (issue #828), forwarded to
    every ``is_claim_stale`` check so all claims in one sweep evaluate against
    a single instant. Returns the per-sweep result lists; under ``dry_run``
    returns the empty summary without touching state, checkouts, or sidecars
    (``reap_sidecar``/``remove_review_checkout`` deletes are NOT write-gated,
    so the whole block must stay behind this guard, matching the pre-
    extraction ``if not self.dry_run:`` gate in ``dispatch_reviews``).
    """
    if self.dry_run or budget_deferral(self, "review_reap") is not None:
        return {
            "verdict_result": {"recorded": [], "missed": []},
            "reconciled_verdicts": [],
            "stalled": [],
            "reaped_checkouts": [],
            "orphaned_checkouts": [],
        }
    reviews_dir = self._layout.reviews_dir
    # The pr-<N> checkout root travels separately from reviews_dir: only the
    # checkout dirs move to the host I/O volume; sidecars, logs and session
    # records (the sweeps' ``reviews_dir`` reads) never do.
    review_checkouts = self._layout.review_checkouts
    legacy_review_checkouts = self._layout.legacy_review_checkouts
    verdict_result = self._reap_review_verdicts(reviews_dir)
    # See the docstring ordering note: stranded-verdict ingestion runs before
    # the stale-claim sweep so a just-recorded verdict is never mistaken for
    # an unclaimed packet (issue #734's decision_already_recorded skip).
    reconciled_verdicts = self._reconcile_stranded_verdicts()
    stalled = _detect_and_handle_stalled_reviews(
        reviews_dir,
        self.paths.state_file,
        self.config,
        self.repo_root,
        write_gate=self.write_gate,
        now=resolved_now,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
    )
    reaped_checkouts = _reap_completed_review_checkouts(
        self.repo_root,
        reviews_dir,
        self.paths.state_file,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
    )
    orphaned_checkouts = _reap_orphaned_review_checkouts(
        self.gh,
        self.repo_root,
        reviews_dir,
        self.paths.state_file,
        self.config,
        write_gate=self.write_gate,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        checkout_scan_roots=self._layout.review_checkout_scan_roots(),
    )
    return {
        "verdict_result": verdict_result,
        "reconciled_verdicts": reconciled_verdicts,
        "stalled": stalled,
        "reaped_checkouts": reaped_checkouts,
        "orphaned_checkouts": orphaned_checkouts,
    }
