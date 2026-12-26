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
    self.gh.invalidate_list_cache()
    if isinstance(self.gh, GitHub):
        self.gh.reset_circuit_breaker()

    deadline = PassDeadline(deadline_exceeded, CommandResult, budget_gate=budget_gate_for(self))
    early = deadline.preflight("loop pass deferred: in-pass deadline already reached")
    if early is not None:
        return early
    sessions_dir = self._layout.sessions_dir
    loop_stalled_entries = _wf._detect_and_handle_stalled_sessions(
        sessions_dir,
        self.paths.state_file,
        self.config,
        write_gate=self.write_gate,
        now=now,
    )
    intake = deadline.phase("intake", self.intake)
    effective_limit = limit if limit is not None else self.config.dispatch.default_limit

    gov = self._apply_concurrency_governor(effective_limit)
    effective_limit = gov.dispatch_limit

    reaped = run_deadline_guarded_maintenance(deadline, self, now=now)

    stalled_entries = _detect_stalled_sessions(sessions_dir, self.config)
    health_transitions: dict[int, dict[str, Any]] = {}
    for entry in stalled_entries:
        health_transitions[entry["issue"]] = {
            "adapter_kind": "unknown",
            "health": entry.get("health", "STALLED"),
            "last_log_line": None,
            "pid": entry.get("pid"),
            "terminal_tool": entry.get("terminal_tool"),
            "terminal_reason": entry.get("terminal_reason"),
        }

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

    dispatch_reviews = deadline.phase("dispatch_reviews", lambda: self.dispatch_reviews(now=now))

    local_lane_result = deadline.phase(
        "local_lane", lambda: self._local_lane(now=now, limit=limit)
    )

    self._drain_local_blocker_patch_equiv()

    reviews: list[dict[str, Any]] = []
    merges: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    merged_prs_for_tripwire: list[dict[str, Any]] | None = dispatch.data.get("merged_prs")
    if not merged_prs_for_tripwire:
        merged_prs_for_tripwire = None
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
    prs = _wf.host_local_prs(self, deadline.call(self.gh.pr_list, []))
    state_snapshot = _wf.load_state_locked(self.paths.state_file)
    merge_train_head = (
        deadline.call(lambda: self._merge_train_head(prs), None)
        if self.config.auto_merge.update_branch_strategy == "front_of_train"
        else None
    )
    branch_validator = self._make_branch_issue_validator()
    fir_confirm_passes = self.config.review.foreign_issue_ref_confirm_passes
    fir_reprobe_hours = self.config.review.foreign_issue_ref_reprobe_hours
    loop_now = now or self.host.clock.now()
    unlinked_pr_entries: list[tuple[dict[str, Any], int]] = []
    unlinked_pr_reasons: dict[int, str] = {}
    linked_prs: dict[int, int] = {}
    merge_queued_aware = partial(
        merge_ready_unless_queued,
        self,
        merge=merge,
        merge_train_head=merge_train_head,
        errors=errors,
        merges=merges,
    )
    for pr in prs:
        if deadline.now():
            break
        issue_number = _wf.linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if issue_number is None:
            unlinked_pr_entries.append((pr, int(pr["number"])))
            continue
        pr_number = int(pr["number"])
        if not pr_fleet_owned(self.gh, self.config, pr, issue_number, state_snapshot):
            unlinked_pr_entries.append((pr, pr_number))
            unlinked_pr_reasons[pr_number] = NOT_FLEET_OWNED_REASON
            continue
        linked_prs[pr_number] = issue_number
        parked = (state_snapshot["prs"].get(str(pr_number)) or {}).get("foreign_issue_ref") or {}
        if parked.get("issue") == issue_number:
            confirmations = parked.get("confirmations")
            confirmed = confirmations is None or confirmations >= fir_confirm_passes
            if confirmed:
                if _wf._should_reprobe_foreign_marker(parked, loop_now, fir_reprobe_hours):
                    try:
                        self.gh.issue_view(issue_number)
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
                    except GitHubNotFoundError as exc:
                        if is_transient_repo_resolution_failure(str(exc)):
                            parked_prs.append(pr_number)
                            continue
                        _wf._touch_foreign_issue_ref_marker(
                            self.paths.state_file, pr_number, issue_number
                        )
                        parked_prs.append(pr_number)
                        continue
                    except PassDeadlineExceeded:
                        deadline.trip()
                        break
                    except GitHubError:
                        parked_prs.append(pr_number)
                        continue
                else:
                    parked_prs.append(pr_number)
                    continue
        open_tracked_prs += 1
        is_merge_head = merge_train_head is None or pr_number == merge_train_head
        try:
            state = _wf.load_state_locked(self.paths.state_file)
            pr_state = state["prs"].get(str(pr_number), {})
            alarm_best_effort(self, pr, pr_state)
            pr_dir_for_decision = self.paths.prs / f"pr-{pr_number}"
            live_head_sha = pr.get("headRefOid")
            resolved_decision = review_decision(pr_dir_for_decision, None, live_head_sha)
            self._refresh_pr_decision_cache(
                pr_number,
                resolved_decision,
                pr_dir_for_decision / "review-decision.json",
            )
            already_approved = resolved_decision.decision == "approved" and pr_state.get(
                "status"
            ) not in ("request_changes", "escalated", "blocked")
            if already_approved:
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
                body_current = packet_body_current_for_skip(
                    self, state, pr_number, pr, resolved_decision
                )
                if head_current and template_current and body_current:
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
                    stale_warning_suppressed = _stale_template_warning_suppressed(
                        pr_state, issue_state
                    )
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
            deadline.trip()
            break
        except GitHubNotFoundError as exc:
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
                log_event(
                    self.paths.state_file,
                    # event-consumer: audit-only -- handled inline via _mark_foreign_issue_ref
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
    self._record_unlinked_pr_skips(
        unlinked_pr_entries,
        now=loop_now,
        linked_prs=linked_prs,
        reasons=unlinked_pr_reasons,
    )
    self._flush_pass_tracker_writes()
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

    if merge_alert_transitions and self.config.notify.enabled:
        digest = _wf._build_attention_digest(
            self.paths.state_file,
            merge_alert_transitions,
            repo=self.repo_root.name,
            state_field="merge_alert",
        )
        if digest:
            _wf.emit_digest(self._layout.notify, digest)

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
        "parked_prs": parked_prs,
    }
    if gov.any_term_enabled:
        data.update(gov.report_fields())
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
    reclamation = deadline.call(lambda: self._maybe_reclaim_worktrees(now=now), None)
    if reclamation is not None:
        data["worktrees_reclaimed"] = reclamation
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
