from __future__ import annotations

from typing import Any, Sequence

from charlie_work.labels import TransitionOutcome
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _attempt_stale_checks_retrigger(
    self,
    pr: dict[str, Any],
    *,
    pr_number: int,
    issue_number: int,
    head_sha: str,
    existing_pr_state: dict[str, Any],
) -> CommandResult | None:
    mergeable = str(pr.get("mergeable") or "").upper()
    if mergeable == "CONFLICTING":
        last_skipped_head = existing_pr_state.get("ci_retrigger_skipped_conflicting_head")
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "ci_retrigger_skipped_conflicting_head": head_sha,
            }
            if last_skipped_head != head_sha:
                state = self._record_event(
                    state,
                    "ci_retrigger_skipped_conflicting",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "head_sha": head_sha,
                    },
                )
            _wf.save_state(self.paths.state_file, state)
        return self._route_janitor_gate_failure_to_rework(
            pr,
            issue_number,
            attempts_key="conflict_rework_attempts",
            max_attempts=self.config.review.max_conflict_rework_attempts,
            reason="merge_conflict",
            router=self._request_merge_conflict_rework,
        )
    if mergeable == "UNKNOWN":
        return None

    raw_attempts = existing_pr_state.get("stale_checks_retrigger_attempts", 0)
    attempts = raw_attempts if isinstance(raw_attempts, int) else 0
    max_retriggers = self.config.review.stale_checks_max_retriggers
    if attempts >= max_retriggers:
        return self._escalate_stale_checks_exhaustion(
            pr_number=pr_number,
            issue_number=issue_number,
            head_sha=head_sha,
            attempts=attempts,
            max_retriggers=max_retriggers,
            existing_pr_state=existing_pr_state,
        )

    last_retrigger_at = existing_pr_state.get("stale_checks_last_retrigger_at")
    if last_retrigger_at:
        last_dt = _wf._parse_iso_timestamp(str(last_retrigger_at))
        if last_dt is not None:
            grace_minutes = self.config.review.stale_checks_grace_minutes
            elapsed_minutes = (self.host.clock.now() - last_dt).total_seconds() / 60.0
            if elapsed_minutes < grace_minutes:
                return None

    close_result = self.gh.pr_close(pr_number)
    if close_result.ok:
        reopen_result = self.gh.pr_reopen(pr_number)
        mechanically_succeeded = reopen_result.ok
    else:
        mechanically_succeeded = False
    method = "close_reopen"
    if not mechanically_succeeded:
        method = "empty_commit"
        branch = str(pr.get("headRefName") or "")
        empty_commit_result = self.gh.push_empty_commit(branch) if branch else None
        mechanically_succeeded = empty_commit_result is not None and empty_commit_result.ok

    if not mechanically_succeeded:
        return None

    new_attempts = attempts + 1
    now_iso = self.host.clock.now().isoformat().replace("+00:00", "Z")
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state["prs"][str(pr_number)] = {
            **state["prs"].get(str(pr_number), {}),
            "number": pr_number,
            "issue_number": issue_number,
            "stale_checks_retrigger_attempts": new_attempts,
            "stale_checks_last_retrigger_at": now_iso,
        }
        state = self._record_event(
            state,
            "ci_retriggered_stale_checks",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "head_sha": head_sha,
                "method": method,
                "attempt": new_attempts,
            },
        )
        _wf.save_state(self.paths.state_file, state)
    return CommandResult(
        False,
        f"CI retrigger attempted for PR #{pr_number} "
        f"(attempt {new_attempts}/{max_retriggers}, method={method})",
        {
            "pr": pr_number,
            "issue": issue_number,
            "stale_checks_retriggered": True,
            "stale_checks_retrigger_method": method,
            "stale_checks_retrigger_attempts": new_attempts,
        },
    )


def _escalate_stale_checks_exhaustion(
    self,
    *,
    pr_number: int,
    issue_number: int,
    head_sha: str,
    attempts: int,
    max_retriggers: int,
    existing_pr_state: dict[str, Any],
) -> CommandResult | None:
    exhaustion_reason = "stale_checks_retrigger_exhausted"
    if exhaustion_reason in frozenset(existing_pr_state.get("escalation_reasons_seen") or []):
        return None

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = _wf._escalate_issue(
            state,
            issue_number,
            reason=exhaustion_reason,
            reason_class="mechanical",
            pr_number=pr_number,
            pr_extra={"stale_checks_retrigger_attempts": attempts},
        )
        state = self._record_event(
            state,
            "stale_checks_retrigger_exhausted",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "head_sha": head_sha,
                "attempts": attempts,
                "max_retriggers": max_retriggers,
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
        f"PR #{pr_number} exhausted stale-checks retrigger cap "
        f"({attempts}/{max_retriggers}); escalated to human",
        {
            "pr": pr_number,
            "issue": issue_number,
            "stale_checks_retrigger_exhausted": True,
            "label_error": label_error,
        },
    )


def _check_janitor_rework_stall(
    self,
    *,
    pr_number: int,
    issue_number: int,
    issue_status: str | None,
    head_sha: str,
    reason: str,
    attempts_key: str,
    stall_since_key: str,
    stall_head_key: str,
    stall_since: Any,
    stall_head: Any,
) -> CommandResult | None:
    progressed = (
        stall_since is not None
        and stall_head is not None
        and bool(head_sha)
        and head_sha != stall_head
    )
    if progressed:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "issue_number": issue_number,
                stall_since_key: None,
                stall_head_key: None,
            }
            _wf.save_state(self.paths.state_file, state)
        stall_since = None
        stall_head = None

    stalled_candidate = issue_status == "rework_requested"
    if not stalled_candidate:
        return None

    started = _wf._parse_iso_timestamp(stall_since) if stall_since is not None else None
    if started is None or stall_head is None:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state["prs"][str(pr_number)] = {
                **state["prs"].get(str(pr_number), {}),
                "number": pr_number,
                "issue_number": issue_number,
                stall_since_key: _wf.utc_now(),
                stall_head_key: head_sha or None,
            }
            _wf.save_state(self.paths.state_file, state)
        return None

    threshold_minutes = self.config.review.rework_stall_minutes
    if threshold_minutes <= 0:
        return None
    elapsed_minutes = (self.host.clock.now() - started).total_seconds() / 60
    if elapsed_minutes < threshold_minutes:
        return None

    escalation_reason = f"{attempts_key}_stall_exceeded"

    raw_skips = _wf.query_events(
        self.paths.state_file,
        kind="rework_issue_fetch_skipped",
        since=stall_since,
    )
    stall_skips = [
        e
        for e in raw_skips
        if isinstance(e, dict)
        and isinstance(e.get("payload"), dict)
        and issue_number in (e["payload"].get("issue_numbers") or [])
    ]
    last_skip = stall_skips[-1] if stall_skips else None
    last_skip_payload = last_skip.get("payload") if isinstance(last_skip, dict) else None
    last_skip_payload_dict = last_skip_payload if isinstance(last_skip_payload, dict) else {}
    last_skip_reason = last_skip_payload_dict.get("reason") or None
    last_skip_issue_numbers = last_skip_payload_dict.get("issue_numbers")
    last_skip_reasons = last_skip_payload_dict.get("reasons")
    last_skip_at = last_skip["ts"] if isinstance(last_skip, dict) else None
    stall_skip_summary = {
        "rework_fetch_skips": len(stall_skips),
        "last_rework_fetch_skip_at": last_skip_at,
        "last_rework_fetch_skip_reason": last_skip_reason,
        "last_rework_fetch_skip_issue_numbers": last_skip_issue_numbers,
        "last_rework_fetch_skip_reasons": last_skip_reasons,
    }

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        attempts_so_far = int(state["prs"].get(str(pr_number), {}).get(attempts_key, 0))
        state = _wf._escalate_issue(
            state,
            issue_number,
            reason=escalation_reason,
            reason_class="mechanical",
            pr_number=pr_number,
            pr_extra={
                stall_since_key: None,
                stall_head_key: None,
            },
        )
        state = self._record_event(
            state,
            "janitor_rework_stalled",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "reason": reason,
                "escalation_reason": escalation_reason,
                "attempts": attempts_so_far,
                "stalled_minutes": round(elapsed_minutes, 1),
                "stall_since": stall_since,
                "head_sha": head_sha,
                **stall_skip_summary,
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
    message = (
        f"PR #{pr_number} janitor {reason} rework stalled "
        f"({round(elapsed_minutes)}m with no progress while {issue_status}); escalated"
    )
    if stall_skips:
        issue_list = last_skip_issue_numbers
        issue_clause = (
            f" issue(s) {issue_list}" if isinstance(issue_list, list) and issue_list else ""
        )
        message += (
            f" (warning: {len(stall_skips)} rework pass(es) since {stall_since}"
            f" could not fetch{issue_clause}; most recent {last_skip_at}"
            f", reason: {last_skip_reason})"
        )
    return CommandResult(
        False,
        message,
        {
            "pr": pr_number,
            "issue": issue_number,
            "janitor_ok": False,
            "escalated": True,
            "escalation_reason": "stalled",
            "label_error": label_error,
            **stall_skip_summary,
        },
    )


def _emit_stale_ci_verdict_requeued(
    self,
    pr_number: int,
    issue_number: int | None,
    reviewed_head_sha: str | None,
    live_head_sha: str,
    required_changes: Sequence[str] | None,
) -> None:
    if self.dry_run:
        return
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        existing_pr_state = state["prs"].get(str(pr_number), {})
        if existing_pr_state.get("stale_ci_verdict_requeued_head") == live_head_sha:
            return
        state["prs"][str(pr_number)] = {
            **existing_pr_state,
            "stale_ci_verdict_requeued_head": live_head_sha,
        }
        state = self._record_event(
            state,
            "stale_ci_verdict_requeued",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "reviewed_head_sha": reviewed_head_sha,
                "required_changes": list(required_changes or []),
            },
        )
        _wf.save_state(self.paths.state_file, state)


def _emit_request_changes_body_changed_requeued(
    self,
    pr_number: int,
    issue_number: int | None,
    decision: dict[str, Any],
    pr: dict[str, Any],
) -> None:
    if self.dry_run:
        return
    live_head_sha = pr.get("headRefOid")
    live_body_sha256 = _wf._body_content_sha256(pr.get("body"))
    requeue_key = f"{live_head_sha}:{live_body_sha256}"
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        existing_pr_state = state["prs"].get(str(pr_number), {})
        if existing_pr_state.get("request_changes_body_changed_requeued_key") == requeue_key:
            return
        state["prs"][str(pr_number)] = {
            **existing_pr_state,
            "request_changes_body_changed_requeued_key": requeue_key,
        }
        state = self._record_event(
            state,
            "request_changes_body_changed_requeued",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "reviewed_head_sha": decision.get("reviewed_head_sha"),
                "live_head_sha": live_head_sha,
                "reviewed_body_sha256": decision.get("reviewed_body_sha256"),
                "live_body_sha256": live_body_sha256,
                "required_changes": list(decision.get("required_changes") or []),
            },
        )
        _wf.save_state(self.paths.state_file, state)
