from __future__ import annotations

from typing import Any, Callable
import logging

from charlie_work.checks import CheckSummary
from charlie_work.labels import TransitionOutcome
from charlie_work import rescue as rescue_helpers
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _route_to_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    summary: str,
    event_kind: str,
    extra_payload: dict[str, Any] | None = None,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    pr_number = int(pr["number"])
    self._write_rework_prompt(pr, issue_number, summary)

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        issue_key = str(issue_number)
        issue_entry = state["issues"].get(issue_key, {})
        state["issues"][issue_key] = {
            **issue_entry,
            "number": issue_number,
            "status": "rework_requested",
            "merge_alert": "OK",
        }
        pr_entry = state["prs"].get(str(pr_number), {})
        state["prs"][str(pr_number)] = {
            **pr_entry,
            "number": pr_number,
            "issue_number": issue_number,
            "status": "rework_requested",
            "decision": pr_entry.get("decision"),
            "reviewed_head_sha": pr_entry.get("reviewed_head_sha"),
            "reviewed_patch_id": pr_entry.get("reviewed_patch_id"),
            "reviewed_body_sha256": pr_entry.get("reviewed_body_sha256"),
            **(extra_state or {}),
        }
        payload = {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "base_ref": pr.get("baseRefName"),
            "head_sha": pr.get("headRefOid"),
            "reviewed_head_sha": decision.get("reviewed_head_sha"),
        }
        if extra_payload:
            payload.update(extra_payload)
        state = self._record_event(state, event_kind, payload)
        _wf.save_state(self.paths.state_file, state)

    result = _wf.transition(
        self.gh,
        self.config.labels,
        issue_number,
        "rework_requested",
        state_path=self.paths.state_file,
        repo=self.repo_root.name,
        pr_number=pr_number,
    )
    if result.outcome == TransitionOutcome.APPLIED:
        return None
    return {
        "edge": "rework_requested",
        "outcome": result.outcome.value,
        "add_failures": result.add_failures,
        "remove_failures": result.remove_failures,
    }


def _request_check_failure_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    summary: CheckSummary,
    *,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    failed_str = ", ".join(summary.failed)
    text = (
        f"CI failed on required check(s) after approval: {failed_str}. The code "
        "changes are already approved; do not re-litigate the review -- push a fix "
        "for the failing check(s)."
    )
    requested_at = _wf.utc_now()
    merged_extra_state = {"check_failure_rework_requested_at": requested_at}
    if extra_state:
        merged_extra_state.update(extra_state)
    return self._route_to_rework(
        pr,
        issue_number,
        decision,
        text,
        "check_failure_rework_requested",
        extra_payload={
            "check_failure_rework_requested_at": requested_at,
            "failed_checks": list(summary.failed),
        },
        extra_state=merged_extra_state,
    )


def _request_merge_conflict_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    *,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    summary = (
        "The PR branch has a merge conflict with the base branch after a base update. "
        "Merge the base branch into the PR branch, resolve the conflicts, and push."
    )
    if decision.get("decision") == "approved":
        summary += " The code changes are already approved; do not re-litigate the review."
    requested_at = _wf.utc_now()
    merged_extra_state = {"conflict_rework_requested_at": requested_at}
    if extra_state:
        merged_extra_state.update(extra_state)
    return self._route_to_rework(
        pr,
        issue_number,
        decision,
        summary,
        "merge_conflict_rework_requested",
        extra_payload={"conflict_rework_requested_at": requested_at},
        extra_state=merged_extra_state,
    )


def _request_readiness_no_ci_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    missing_checks: tuple[str, ...],
) -> dict[str, Any] | None:
    summary = (
        "The PR was approved but the required CI checks have not started after the "
        f"configured readiness timeout ({self.config.auto_merge.readiness_no_ci_minutes} minutes). "
        f"Required checks: {', '.join(missing_checks)}. Push an empty commit or amend the head "
        "to re-trigger CI. The code changes are already approved; do not re-litigate the review."
    )
    requested_at = _wf.utc_now()
    return self._route_to_rework(
        pr,
        issue_number,
        decision,
        summary,
        "readiness_no_ci_rework_requested",
        extra_payload={
            "missing_checks": missing_checks,
            "readiness_no_ci_rework_requested_at": requested_at,
        },
        extra_state={
            "readiness_no_ci_rework_requested_at": requested_at,
        },
    )


def _route_janitor_gate_failure_to_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    *,
    attempts_key: str,
    max_attempts: int,
    reason: str,
    router: Callable[..., dict[str, Any] | None],
) -> CommandResult | None:
    pr_number = int(pr["number"])
    head_sha = str(pr.get("headRefOid") or "")
    last_head_key = f"{attempts_key}_last_head"
    stall_since_key = f"{attempts_key}_stall_since"
    stall_head_key = f"{attempts_key}_stall_head"
    snapshot = _wf.load_state_locked(self.paths.state_file)
    existing_pr_state = snapshot.get("prs", {}).get(str(pr_number), {})
    issue_state = snapshot.get("issues", {}).get(str(issue_number), {})
    issue_status = issue_state.get("status")
    current_escalation_reasons = frozenset(
        {f"{attempts_key}_cap_exceeded", f"{attempts_key}_stall_exceeded"}
    )
    issue_seen = frozenset(issue_state.get("escalation_reasons_seen") or [])
    pr_seen = frozenset(existing_pr_state.get("escalation_reasons_seen") or [])
    if current_escalation_reasons & (issue_seen | pr_seen):
        return None
    rework_pending = issue_status in ("rework_requested", "dispatched", "dispatch_pending")
    counted_head = existing_pr_state.get(last_head_key)
    if rework_pending:
        settled_new_conflicted_head = (
            reason == "merge_conflict"
            and issue_status == "rework_requested"
            and bool(head_sha)
            and head_sha != counted_head
        )
        if not settled_new_conflicted_head:
            stall_result = self._check_janitor_rework_stall(
                pr_number=pr_number,
                issue_number=issue_number,
                issue_status=issue_status,
                head_sha=head_sha,
                reason=reason,
                attempts_key=attempts_key,
                stall_since_key=stall_since_key,
                stall_head_key=stall_head_key,
                stall_since=existing_pr_state.get(stall_since_key),
                stall_head=existing_pr_state.get(stall_head_key),
            )
            if stall_result is not None:
                return stall_result
            return None
        if not counted_head:
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                state["prs"][str(pr_number)] = {
                    **state["prs"].get(str(pr_number), {}),
                    "number": pr_number,
                    "issue_number": issue_number,
                    last_head_key: head_sha,
                    stall_since_key: None,
                    stall_head_key: None,
                }
                _wf.save_state(self.paths.state_file, state)
            return None
    head_settled = rework_pending
    if existing_pr_state.get("last_rework_was_startup_death") and not head_settled:
        decision = self._review_decision(pr_number)
        route_extra_state: dict[str, Any] = {
            "last_rework_failure_kind": None,
            "last_rework_was_startup_death": False,
        }
        if head_sha:
            route_extra_state[last_head_key] = head_sha
        label_error = router(pr, issue_number, decision, extra_state=route_extra_state)
        return CommandResult(
            True,
            f"PR #{pr_number} requeued after startup death "
            f"({existing_pr_state.get('last_rework_failure_kind')}); "
            f"{attempts_key} not incremented",
            {
                "pr": pr_number,
                "issue": issue_number,
                "routed_to_rework": True,
                "rework_reason": reason,
                "startup_death_requeue": True,
                "label_error": label_error,
            },
        )
    attempts = int(existing_pr_state.get(attempts_key, 0)) + 1

    deferred_verdict = _wf._defer_janitor_cap_escalation_for_live_worker(
        issue_number,
        issue_state if isinstance(issue_state, dict) else {},
        attempts_key=attempts_key,
        attempts=attempts,
        max_attempts=max_attempts,
        sessions_dir=self._layout.sessions_dir,
        config=self.config,
        write_gate=self.write_gate,
        now=self.host.clock.now(),
    )
    if deferred_verdict is not None:
        return CommandResult(
            True,
            f"PR #{pr_number} janitor {reason} rework cap exceeded "
            f"({attempts}/{max_attempts}); escalation deferred -- {deferred_verdict.reason}",
            {
                "pr": pr_number,
                "issue": issue_number,
                "janitor_ok": False,
                "escalation_deferred_live_worker": True,
                "rework_reason": reason,
                "attempts": attempts,
            },
        )

    if (
        max_attempts > 0
        and attempts > max_attempts
        and self.config.rescue.enabled
        and not existing_pr_state.get("rescue_attempted")
    ):
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "issue_number": issue_number,
                attempts_key: attempts,
                **rescue_helpers.build_rescue_dataclass_kwargs(reason),
                "rescue_dispatched_at": _wf.utc_now(),
                "last_rework_failure_kind": None,
                "last_rework_was_startup_death": False,
            }
            state = self._record_event(
                state,
                "rescue_dispatched",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "cause": reason,
                    "attempts": attempts,
                },
            )
            _wf.save_state(self.paths.state_file, state)
        decision = self._review_decision(pr_number)
        route_extra_state: dict[str, Any] = {attempts_key: attempts}
        if head_sha:
            route_extra_state[last_head_key] = head_sha
        route_extra_state["last_rework_failure_kind"] = None
        route_extra_state["last_rework_was_startup_death"] = False
        label_error = router(pr, issue_number, decision, extra_state=route_extra_state)
        return CommandResult(
            True,
            f"PR #{pr_number} janitor {reason} rework cap exceeded "
            f"({attempts}/{max_attempts}); rescue tier dispatched instead of escalating",
            {
                "pr": pr_number,
                "issue": issue_number,
                "janitor_ok": False,
                "routed_to_rework": True,
                "rescue_dispatched": True,
                "rework_reason": reason,
                "label_error": label_error,
            },
        )

    if max_attempts > 0 and attempts > max_attempts:
        escalation_reason = f"{attempts_key}_cap_exceeded"
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            worker_launched = _wf._worker_launched_before_cap_escalation(state, issue_number)
            state = _wf._escalate_issue(
                state,
                issue_number,
                reason=escalation_reason,
                reason_class="mechanical",
                pr_number=pr_number,
                pr_extra=_wf._cap_escalation_pr_extra(
                    attempts_key, attempts, worker_launched, head_sha=head_sha
                ),
            )
            state = self._record_event(
                state,
                "janitor_rework_escalated",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "reason": reason,
                    "escalation_reason": escalation_reason,
                    "attempts": attempts,
                    "worker_launched": worker_launched,
                },
            )
            _wf.save_state(self.paths.state_file, state)
        edge = _wf._escalation_edge("escalated", "mechanical")
        result = _wf.transition(
            self.gh,
            self.config.labels,
            issue_number,
            edge,
            state_path=self.paths.state_file,
            repo=self.repo_root.name,
            pr_number=pr_number,
        )
        label_error = None
        if result.outcome != TransitionOutcome.APPLIED:
            label_error = {
                "edge": edge,
                "outcome": result.outcome.value,
                "add_failures": result.add_failures,
                "remove_failures": result.remove_failures,
            }
        return CommandResult(
            False,
            f"PR #{pr_number} janitor {reason} rework cap exceeded "
            f"({attempts}/{max_attempts}); escalated",
            {
                "pr": pr_number,
                "issue": issue_number,
                "janitor_ok": False,
                "escalated": True,
                "label_error": label_error,
            },
        )

    if rework_pending:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "issue_number": issue_number,
                attempts_key: attempts,
                last_head_key: head_sha,
                stall_since_key: None,
                stall_head_key: None,
                "last_rework_failure_kind": None,
                "last_rework_was_startup_death": False,
            }
            state = self._record_event(
                state,
                "janitor_rework_cycle_failed",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "reason": reason,
                    "attempts": attempts,
                    "head_sha": head_sha,
                },
            )
            _wf.save_state(self.paths.state_file, state)
        return None

    decision = self._review_decision(pr_number)
    route_extra_state: dict[str, Any] = {attempts_key: attempts}
    if head_sha:
        route_extra_state[last_head_key] = head_sha
    route_extra_state["last_rework_failure_kind"] = None
    route_extra_state["last_rework_was_startup_death"] = False
    label_error = router(pr, issue_number, decision, extra_state=route_extra_state)
    return CommandResult(
        True,
        f"PR #{pr_number} routed to rework ({reason}, attempt {attempts}/{max_attempts})",
        {
            "pr": pr_number,
            "issue": issue_number,
            "routed_to_rework": True,
            "rework_reason": reason,
            "label_error": label_error,
        },
    )


def _reroute_stranded_request_changes(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
) -> dict[str, Any] | None:
    state = _wf.load_state_locked(self.paths.state_file)
    issue_entry = state.get("issues", {}).get(str(issue_number), {})
    issue_status = issue_entry.get("status")
    if issue_status in _wf._REWORK_ALREADY_ROUTED_STATUSES:
        return None
    if issue_status == "closed" and issue_entry.get("stranded_skip_closed"):
        return None
    try:
        issue = self.gh.issue_view(issue_number)
    except Exception:
        logging.getLogger(__name__).warning(
            "stranded_request_changes restorer for issue %s deferred "
            "(GitHub issue fetch failed); will retry next pass",
            issue_number,
            exc_info=True,
        )
        return None
    if str(issue.get("state") or "OPEN").upper() == "CLOSED":
        self._handle_stranded_closed_issue(pr, issue_number, issue)
        return None
    return self._route_to_rework(
        pr,
        issue_number,
        decision,
        decision.get("summary") or "",
        "stranded_request_changes_rework_requested",
    )
