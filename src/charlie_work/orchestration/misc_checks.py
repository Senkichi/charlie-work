from __future__ import annotations

from dataclasses import asdict
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.checks import (
    CheckSummary,
    classify_infra_failures,
    is_infra_blocked_check,
    summarize_checks,
    workflow_run_terminal_by_id,
)
from charlie_work.carry_forward_signature import stored_signature_matches
from charlie_work.ci_backlog import defer_infra_rerun_for_backlog, infra_rerun_backlog
import charlie_work.infra_rerun_refusal as _refusal
from charlie_work.janitor import (
    CarryForwardCheck,
    DiffContentSignature,
    _diff_content_signature,
    _unwind_skipped_rerun_attempts,
    is_stale_ci_verdict,
    required_check_citation_names,
)


def _check_carry_forward(self, pr_number: int, decision: dict[str, Any]) -> CarryForwardCheck:
    live_diff = self.gh.pr_diff(pr_number) or ""
    if not live_diff:
        return CarryForwardCheck(None, "", DiffContentSignature((), frozenset()))

    live_patch_id = _wf._calculate_patch_id(live_diff)
    live_signature = _diff_content_signature(live_diff)

    reviewed_patch_id = decision.get("reviewed_patch_id") or ""
    if not reviewed_patch_id:
        return CarryForwardCheck(None, live_patch_id, live_signature)

    signature_matches = stored_signature_matches(decision, live_signature)
    if live_patch_id and live_patch_id == reviewed_patch_id:
        if signature_matches is None:
            return CarryForwardCheck("patch-id", live_patch_id, live_signature)
        if signature_matches:
            return CarryForwardCheck("patch-id", live_patch_id, live_signature)
        return CarryForwardCheck(None, live_patch_id, live_signature)

    if signature_matches is None:
        return CarryForwardCheck(None, live_patch_id, live_signature)

    if decision.get("reviewed_has_binary") or live_signature.has_binary:
        return CarryForwardCheck(None, live_patch_id, live_signature)

    if signature_matches:
        return CarryForwardCheck("line-content", live_patch_id, live_signature)

    return CarryForwardCheck(None, live_patch_id, live_signature)


def _still_valid_recorded_verdict(
    self, pr_number: int, live_head_sha: str | None
) -> tuple[dict[str, Any], str] | None:
    decision = self._review_decision(pr_number)
    decision_value = decision.get("decision")
    if decision_value not in ("approved", "request_changes", "blocked"):
        return None
    reviewed_head_sha = decision.get("reviewed_head_sha")
    if live_head_sha is not None and reviewed_head_sha == live_head_sha:
        return (
            decision,
            f"the recorded {decision_value} verdict is still valid at the "
            f"live head ({live_head_sha})",
        )
    check = self._check_carry_forward(pr_number, decision)
    if not check.carry_forward:
        return None
    return (
        decision,
        f"the recorded {decision_value} verdict at {reviewed_head_sha} "
        f"carries forward to the live head ({live_head_sha}) via "
        f"{check.tier} carry-forward",
    )


def review_verdict_guard(self, pr_number: int) -> CommandResult | None:
    pr = self.gh.pr_view(pr_number)
    if not pr:
        return None
    result = self._still_valid_recorded_verdict(pr_number, pr.get("headRefOid"))
    if result is None:
        return None
    _decision, reason = result
    refusal = f"refusing to regenerate the review packet for PR #{pr_number}: {reason}"
    return CommandResult(
        False,
        f"{refusal}\n{refusal} -- pass --force-rereview to discard it",
        {},
    )


def _enrich_checks_infra_blocked(
    self, checks: list[dict[str, Any]] | None, required: tuple[str, ...]
) -> list[dict[str, Any]]:
    if not checks or not required:
        return list(checks or [])
    cfg = self.config.auto_merge.infra_blocked
    if not cfg.enabled:
        return list(checks)
    required_set = set(required)
    enriched: list[dict[str, Any]] = []
    for check in checks:
        name = str(check.get("name") or "")
        if name in required_set and str(check.get("state") or "").upper() == "FAILURE":
            check_run_id = check.get("databaseId")
            if isinstance(check_run_id, int):
                job = self.gh.actions_job(check_run_id)
                annotations = self.gh.check_run_annotations(check_run_id)
                if job is not None and is_infra_blocked_check(job, annotations, cfg):
                    check = {**check, "state": "INFRA_BLOCKED"}
        enriched.append(check)
    return enriched


def _is_stale_ci_request_changes(self, pr_number: int, decision: dict[str, Any]) -> bool:
    required = self.config.auto_merge.required_checks
    if not required:
        return False
    if required_check_citation_names(decision, required) is None:
        return False
    checks = self.gh.pr_checks(pr_number)
    if checks is None:
        return False
    return is_stale_ci_verdict(decision, summarize_checks(checks, required))


def _drive_infra_rerun_or_escalate(
    self,
    pr_number: int,
    issue_number: int | None,
    *,
    head_sha: Any,
    rerun_run_ids: tuple[int, ...],
    infra_rerun_attempts: dict[str, Any],
    definitive_failed: tuple[str, ...],
    escalate_exhausted: bool,
    ok: bool,
    extra_data: dict[str, Any] | None = None,
) -> CommandResult | None:
    infra_rerun_errors: list[str] = []
    infra_triggered_run_ids: list[int] = []
    still_deferred: set[int] = set()
    newly_deferred: set[int] = set()
    new_deferred: set[int] = set()
    deferred_for_head: set[int] = set()
    head_key = str(head_sha or "")
    persisted_attempts = infra_rerun_attempts
    refused_for_head: set[int] = set()
    newly_refused: set[int] = set()
    if rerun_run_ids:
        if head_key:
            refused_for_head = _refusal.load_refused_run_ids(
                self.paths.state_file, pr_number, head_key
            )
        if head_key:
            raw_deferred = (
                _wf.load_state_locked(self.paths.state_file)
                .get("prs", {})
                .get(str(pr_number), {})
                .get("infra_rerun_deferred")
                or {}
            )
            if isinstance(raw_deferred, dict):
                for raw_id in raw_deferred.get(head_key) or []:
                    try:
                        deferred_for_head.add(int(raw_id))
                    except (TypeError, ValueError):
                        continue

        attempt_run_ids: list[int] = []
        terminal_by_id: dict[int, bool] | None = None
        for run_id in rerun_run_ids:
            if run_id in refused_for_head:
                continue
            if run_id in deferred_for_head:
                if terminal_by_id is None:
                    terminal_by_id = workflow_run_terminal_by_id(
                        self.gh.workflow_runs_for_head(head_key)
                    )
                if terminal_by_id is not None and terminal_by_id.get(run_id) is False:
                    still_deferred.add(run_id)
                    continue
            attempt_run_ids.append(run_id)

        if attempt_run_ids:
            backlog = infra_rerun_backlog(self)
            if backlog is not None:
                return defer_infra_rerun_for_backlog(
                    self,
                    pr_number,
                    issue_number,
                    head_key=head_key,
                    rerun_run_ids=rerun_run_ids,
                    backlog_seconds=backlog,
                    ok=ok,
                    extra_data=extra_data,
                )

        for run_id in attempt_run_ids:
            result = self.gh.workflow_run_command(run_id, "rerun")
            if result.ok:
                infra_triggered_run_ids.append(run_id)
            else:
                error = result.error or f"gh run rerun {run_id} exited {result.returncode}"
                infra_rerun_errors.append(error)
                if _wf._is_rerun_already_running_error(error):
                    newly_deferred.add(run_id)
                elif _refusal.is_permanent_rerun_refusal(error):
                    newly_refused.add(run_id)
        new_deferred = still_deferred | newly_deferred
        persisted_attempts = _unwind_skipped_rerun_attempts(
            infra_rerun_attempts, head_key, still_deferred | refused_for_head
        )

        if infra_triggered_run_ids and not infra_rerun_errors:
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                state["prs"][str(pr_number)] = {
                    **state["prs"].get(str(pr_number), {}),
                    "number": pr_number,
                    "issue_number": issue_number,
                    "infra_rerun_attempts": persisted_attempts,
                    "infra_rerun_deferred": (
                        {head_key: sorted(new_deferred)} if new_deferred else {}
                    ),
                    "infra_rerun_backlog_deferred": {},
                }
                state = self._record_event(
                    state,
                    "infra_rerun_triggered",
                    {
                        "pr_number": pr_number,
                        "run_ids": infra_triggered_run_ids,
                        "head_sha": head_sha,
                    },
                )
                self.write_gate.save_state(state)
            return CommandResult(
                ok,
                f"infra rerun triggered for PR #{pr_number}: run(s) "
                + ", ".join(str(rid) for rid in infra_triggered_run_ids),
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    **(extra_data or {}),
                    "infra_rerun_run_ids": infra_triggered_run_ids,
                },
            )

        if infra_rerun_errors:
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                state["prs"][str(pr_number)] = {
                    **state["prs"].get(str(pr_number), {}),
                    "number": pr_number,
                    "issue_number": issue_number,
                    "infra_rerun_deferred": (
                        {head_key: sorted(new_deferred)} if new_deferred else {}
                    ),
                    **_refusal.refused_state_patch(head_key, refused_for_head | newly_refused),
                }
                state = self._record_event(
                    state,
                    "infra_rerun_failed",
                    {
                        "pr_number": pr_number,
                        "run_ids": list(rerun_run_ids),
                        "errors": infra_rerun_errors,
                        "deferred_run_ids": sorted(newly_deferred),
                        "refused_run_ids": sorted(newly_refused),
                    },
                )
                self.write_gate.save_state(state)

    refused_now = (refused_for_head | newly_refused) & set(rerun_run_ids)
    refusal_escalate = bool(refused_now) and _refusal.refusal_is_sole_remaining_work(
        self.paths.state_file,
        pr_number,
        dispatched=bool(infra_triggered_run_ids),
        deferred=bool(still_deferred or newly_deferred),
        errors=infra_rerun_errors,
    )
    if escalate_exhausted and issue_number is not None and (definitive_failed or refusal_escalate):
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state = _wf._escalate_issue(
                state,
                issue_number,
                reason="infra_rerun_cap_exceeded" if definitive_failed else "infra_rerun_refused",
                reason_class="mechanical",
                pr_number=pr_number,
                pr_extra={"infra_rerun_attempts": persisted_attempts},
            )
            state = self._record_event(
                state,
                "infra_rerun_escalated",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "checks": list(definitive_failed),
                    "refused_run_ids": sorted(refused_now),
                },
            )
            self.write_gate.save_state(state)
        edge = _wf._escalation_edge("escalated", "mechanical")
        transition_result = self.write_gate.transition(
            self.gh, self.config.labels, issue_number, edge
        )
        label_error = None
        if transition_result.outcome != _wf.TransitionOutcome.APPLIED:
            label_error = {
                "edge": edge,
                "outcome": transition_result.outcome.value,
                "add_failures": transition_result.add_failures,
                "remove_failures": transition_result.remove_failures,
            }
        return CommandResult(
            ok,
            f"PR #{pr_number} infra-failed check(s) exhausted rerun cap: "
            + ", ".join(definitive_failed)
            if definitive_failed
            else f"PR #{pr_number} infra rerun refused by GitHub for run(s) "
            + ", ".join(str(r) for r in sorted(refused_now)),
            {
                "pr": pr_number,
                "issue": issue_number,
                **(extra_data or {}),
                "infra_escalated": True,
                "label_error": label_error,
            },
        )

    if (
        not infra_triggered_run_ids
        and (still_deferred or newly_deferred)
        and all(_wf._is_rerun_already_running_error(e) for e in infra_rerun_errors)
    ):
        if new_deferred != deferred_for_head and head_key and not infra_rerun_errors:
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                state["prs"][str(pr_number)] = {
                    **state["prs"].get(str(pr_number), {}),
                    "number": pr_number,
                    "issue_number": issue_number,
                    "infra_rerun_deferred": (
                        {head_key: sorted(new_deferred)} if new_deferred else {}
                    ),
                }
                self.write_gate.save_state(state)
        return CommandResult(
            ok,
            f"PR #{pr_number} infra rerun deferred: workflow run(s) "
            + ", ".join(str(rid) for rid in sorted(new_deferred))
            + " still in progress",
            {
                "pr": pr_number,
                "issue": issue_number,
                **(extra_data or {}),
                "infra_rerun_run_ids": list(rerun_run_ids),
                "infra_rerun_deferred_run_ids": sorted(new_deferred),
                "already_running": True,
            },
        )

    return None


def _merge_ready_infra_remediation(
    self,
    pr_number: int,
    pr: dict[str, Any],
    issue_number: int | None,
    decision: dict[str, Any],
    enriched_checks: list[dict[str, Any]],
    summary: CheckSummary,
    *,
    approved: bool,
    sync_failed: bool,
    merge_conflict: bool,
) -> CommandResult | None:
    if (
        (not approved and self.config.auto_merge.require_approved_review)
        or sync_failed
        or issue_number is None
        or bool(pr.get("isDraft"))
        or not summary.infra_failed
        or summary.failed
        or summary.missing
        or summary.unavailable
        or summary.infra_blocked
    ):
        return None
    snap = _wf.load_state_locked(self.paths.state_file)
    pr_escalated, issue_escalated = _wf._escalation_flags(
        snap.get("prs", {}).get(str(pr_number), {}),
        snap.get("issues", {}).get(str(issue_number), {}),
    )
    if pr_escalated or issue_escalated:
        return None
    pr_state = snap.get("prs", {}).get(str(pr_number), {})
    debounce = classify_infra_failures(
        enriched_checks,
        self.config.auto_merge.required_checks,
        pr_state,
        str(pr.get("headRefOid") or "") or None,
        record_attempts=True,
        attempt_cap=self.config.auto_merge.infra_rerun_attempt_cap,
    )
    return self._drive_infra_rerun_or_escalate(
        pr_number,
        issue_number,
        head_sha=pr.get("headRefOid"),
        rerun_run_ids=debounce.rerun_run_ids,
        infra_rerun_attempts=debounce.infra_rerun_attempts,
        definitive_failed=debounce.definitive_failed,
        escalate_exhausted=True,
        ok=True,
        extra_data={
            "can_merge": False,
            "merged": False,
            "review_decision": decision,
            "checks": asdict(summary),
            "checks_unavailable": False,
            "consecutive_failed_merge_attempts": int(
                pr_state.get("consecutive_failed_merge_attempts", 0)
            ),
            "merge_attempt_alarm": False,
            "merge_attempt_warning": None,
            "merge_conflict": merge_conflict,
            "label_error": None,
        },
    )
