from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    SINK_STATUSES,
    arm_deescalation_pass,
    is_deescalation_due,
)
from charlie_work.unescalate_reset_fields import (
    UNESCALATE_CLEARED_AT_KEY,
    UNESCALATE_CLEARED_REASON_KEY,
)
from charlie_work.worktree import WORKTREE_UNSAFE_KINDS
import charlie_work.workflow as _wf


def _deescalate_mechanical_issue(self, issue_number: int) -> dict[str, Any]:
    if self.dry_run:
        return _wf._deescalation_skip("dry_run", issue_number)
    state = _wf.load_state_locked(self.paths.state_file)
    issue_key = str(issue_number)
    issue_entry = state.get("issues", {}).get(issue_key, {})
    if not isinstance(issue_entry, dict):
        return _wf._deescalation_skip("invalid_issue_entry", issue_number)
    if issue_entry.get("status") not in SINK_STATUSES:
        return _wf._deescalation_skip("not_escalated", issue_number)
    if issue_entry.get("reason_class") != "mechanical":
        return _wf._deescalation_skip("not_mechanical", issue_number)

    cleared_reason = issue_entry.get(UNESCALATE_CLEARED_REASON_KEY)
    cleared_at = _wf._parse_iso_timestamp(issue_entry.get(UNESCALATE_CLEARED_AT_KEY))
    recurrence_window_minutes = self.config.deescalation.identical_reason_recurrence_window_minutes
    if (
        recurrence_window_minutes > 0
        and isinstance(cleared_reason, str)
        and cleared_reason
        and cleared_reason == issue_entry.get("escalation_reason")
        and cleared_at is not None
        and self.host.clock.now() - cleared_at <= timedelta(minutes=recurrence_window_minutes)
    ):
        with _wf.state_lock(self.paths.state_file):
            fresh_state = _wf.load_state(self.paths.state_file)
            fresh_entry = fresh_state["issues"].get(issue_key, {})
            if not isinstance(fresh_entry, dict) or (
                fresh_entry.get("status") not in SINK_STATUSES
                or fresh_entry.get("reason_class") != "mechanical"
                or fresh_entry.get("escalation_reason") != cleared_reason
                or fresh_entry.get(UNESCALATE_CLEARED_REASON_KEY) != cleared_reason
            ):
                return _wf._deescalation_skip("promotion_raced", issue_number)
            fresh_state["issues"][issue_key] = {
                **fresh_entry,
                "number": issue_number,
                "reason_class": "judgment",
            }
            fresh_state = self.write_gate.record_event(
                fresh_state,
                "deescalation_recurrence_promoted",
                {
                    "issue_number": issue_number,
                    "escalation_reason": cleared_reason,
                    UNESCALATE_CLEARED_AT_KEY: issue_entry.get(UNESCALATE_CLEARED_AT_KEY),
                    "window_minutes": recurrence_window_minutes,
                },
            )
            self.write_gate.save_state(fresh_state)
        result = self.write_gate.transition(self.gh, self.config.labels, issue_number, "escalated")
        _wf._record_issue_label_error(
            self.paths.state_file, self.write_gate, issue_number, "escalated", result
        )
        return {
            "promoted_to_judgment": True,
            "issue_number": issue_number,
            "escalation_reason": cleared_reason,
        }

    max_auto = self.config.deescalation.max_auto_deescalations
    auto_count = int(issue_entry.get("auto_deescalation_count", 0) or 0)
    if auto_count >= max_auto:
        if issue_entry.get("deescalation_cap_notified_at"):
            return _wf._deescalation_skip("cap_already_notified", issue_number)
        with _wf.state_lock(self.paths.state_file):
            fresh_state = _wf.load_state(self.paths.state_file)
            fresh_entry = fresh_state["issues"].get(issue_key, {})
            if not isinstance(fresh_entry, dict) or fresh_entry.get(
                "deescalation_cap_notified_at"
            ):
                return _wf._deescalation_skip("cap_notify_raced", issue_number)
            fresh_state["issues"][issue_key] = {
                **fresh_entry,
                "number": issue_number,
                "deescalation_cap_notified_at": _wf.utc_now(),
            }
            fresh_state = self.write_gate.record_event(
                fresh_state,
                "deescalation_cap_exhausted",
                {
                    "issue_number": issue_number,
                    "auto_deescalation_count": auto_count,
                    "max_auto_deescalations": max_auto,
                },
            )
            self.write_gate.save_state(fresh_state)
        self.write_gate.transition(self.gh, self.config.labels, issue_number, "escalated")
        return {"cap_exhausted": True, "issue_number": issue_number}

    pr_number: int | None = None
    for key, entry in state.get("prs", {}).items():
        if (
            isinstance(entry, dict)
            and entry.get("issue_number") == issue_number
            and entry.get("status") not in ("merged", "closed")
            and key.isdigit()
        ):
            pr_number = int(key)
            break
    if pr_number is None:
        return _wf._deescalation_skip("no_open_pr", issue_number)

    from charlie_work.worker import issue_worker_liveness

    liveness = issue_worker_liveness(
        issue_number, issue_entry, self._layout.sessions_dir, self.config, self.host.clock.now()
    )
    if liveness.live:
        return _wf._deescalation_skip("worker_live", issue_number)

    if issue_entry.get("escalation_reason") in WORKTREE_UNSAFE_KINDS:
        unsafe_reason = self._worktree_still_unsafe(issue_number, state)
        if unsafe_reason:
            return _wf._deescalation_skip("worktree_still_unsafe", issue_number)

    pr = self.gh.pr_view(pr_number)
    routed_head = state["prs"][str(pr_number)].get(_wf.EMPTY_DIFF_ROUTED_HEAD_FIELD)
    if (
        issue_entry.get("escalation_reason") == _wf.EMPTY_DIFF_ESCALATION_REASON
        and routed_head
        and routed_head == pr.get("headRefOid")
    ):
        return _wf._deescalation_skip("empty_diff_head_unchanged", issue_number)
    pr_state_str = str(pr.get("state") or "").upper()
    mergeable = str(pr.get("mergeable") or "").upper()
    checks = self.gh.pr_checks(pr_number)
    diff = self.gh.pr_diff(pr_number)
    pr_entry_for_janitor = state.get("prs", {}).get(str(pr_number))
    review_decision = self._review_decision(pr_number)
    janitor_verdict = _wf.run_janitor(
        pr,
        checks,
        self.config,
        pr_state=pr_entry_for_janitor if isinstance(pr_entry_for_janitor, dict) else None,
        repo_root=self.repo_root,
        pr_diff=diff,
        review_decision=review_decision,
        pr_commits=(
            self.gh.pr_commits(pr_number)
            if _wf.no_op_escape_needs_pr_commits(
                self.config.test_adequacy, review_decision, pr.get("headRefOid")
            )
            else None
        ),
    )

    with _wf.state_lock(self.paths.state_file):
        fresh_state = _wf.load_state(self.paths.state_file)
        fresh_pr_entry = fresh_state["prs"].get(str(pr_number))
        if isinstance(fresh_pr_entry, dict):
            fresh_state["prs"][str(pr_number)] = {
                **fresh_pr_entry,
                "janitor_ok": janitor_verdict.ok,
                "janitor_failures": list(janitor_verdict.failures),
                "is_missing_checks_only_block": janitor_verdict.is_missing_checks_only_block,
            }
        fresh_issue_entry = fresh_state["issues"].get(issue_key)
        if not isinstance(fresh_issue_entry, dict) or (
            fresh_issue_entry.get("status") not in SINK_STATUSES
            or fresh_issue_entry.get("reason_class") != "mechanical"
        ):
            self.write_gate.save_state(fresh_state)
            return _wf._deescalation_skip("changed_concurrently", issue_number)

        if pr_state_str != "OPEN":
            self.write_gate.save_state(fresh_state)
            return _wf._deescalation_skip("pr_not_open", issue_number)
        if mergeable == "CONFLICTING":
            self.write_gate.save_state(fresh_state)
            return _wf._deescalation_skip("pr_conflicting", issue_number)
        if not janitor_verdict.ok:
            self.write_gate.save_state(fresh_state)
            return _wf._deescalation_skip("janitor_blocked", issue_number)

        cleared_condition = fresh_issue_entry.get("escalation_reason")
        cleared_auto_count = auto_count + 1
        current_terminal_since = fresh_issue_entry.get("terminal_since")
        budget_reset_needed = (
            "rework_budget_reset_for_terminal_since" not in fresh_issue_entry
            or fresh_issue_entry.get("rework_budget_reset_for_terminal_since")
            != current_terminal_since
        )
        updated_issue_entry = {
            **fresh_issue_entry,
            "number": issue_number,
            "status": PASSIVE_OPEN_STATUS,
            "auto_deescalation_count": cleared_auto_count,
        }
        if budget_reset_needed:
            updated_issue_entry["rework_budget_reset_for_terminal_since"] = current_terminal_since
        _wf.clear_escalation(updated_issue_entry)
        updated_issue_entry.pop("label_error", None)
        fresh_state["issues"][issue_key] = updated_issue_entry
        _wf.clear_escalation_on_issue_prs(fresh_state, issue_number)
        _wf._reset_linked_pr_status_to_passive_open(fresh_state, pr_number)
        counter_reset = False
        if budget_reset_needed:
            fresh_pr = fresh_state["prs"].get(str(pr_number))
            if isinstance(fresh_pr, dict):
                reset_spec = self._REWORK_BUDGET_RESET_BY_ESCALATION_REASON.get(cleared_condition)
                if reset_spec is not None:
                    counter_fields, companion_fields = reset_spec
                    for _counter_field in counter_fields:
                        fresh_pr[_counter_field] = 0
                    for _field in companion_fields:
                        fresh_pr.pop(_field, None)
                    counter_reset = True
            for _issue_field in self._ISSUE_BUDGET_RESET_BY_ESCALATION_REASON.get(
                cleared_condition, ()
            ):
                if _issue_field in updated_issue_entry:
                    updated_issue_entry.pop(_issue_field)
                    counter_reset = True
        fresh_state = self.write_gate.record_event(
            fresh_state,
            "deescalation_cleared",
            {
                "issue_number": issue_number,
                "pr_number": pr_number,
                "reason_class": "mechanical",
                "cleared_condition": cleared_condition,
                "pr_mergeable": mergeable,
                "janitor_ok": janitor_verdict.ok,
                "auto_deescalation_count": cleared_auto_count,
                "rework_budget_reset": counter_reset,
                "rework_budget_reset_needed": budget_reset_needed,
            },
        )
        self.write_gate.save_state(fresh_state)

    result = self.write_gate.transition(
        self.gh, self.config.labels, issue_number, "unescalated_pr_open"
    )
    _wf._record_issue_label_error(
        self.paths.state_file, self.write_gate, issue_number, "unescalated_pr_open", result
    )

    return {
        "cleared": True,
        "issue_number": issue_number,
        "pr_number": pr_number,
        "cleared_condition": cleared_condition,
    }


def _maybe_deescalate_mechanical(self) -> None:
    if not self.config.deescalation.enabled:
        return

    state_file = self.paths.state_file
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        if not is_deescalation_due(state):
            return
        state = self._backfill_missing_reason_classes(state)
        self.write_gate.save_state(state)
        candidates = sorted(
            int(num)
            for num, entry in state.get("issues", {}).items()
            if isinstance(entry, dict)
            and entry.get("status") in SINK_STATUSES
            and entry.get("reason_class") == "mechanical"
            and str(num).isdigit()
        )

    next_deescalation_at = (
        (self.host.clock.now() + timedelta(minutes=self.config.deescalation.interval_minutes))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    cleared: list[dict[str, Any]] = []
    cap_exhausted: list[int] = []
    promoted: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for issue_number in candidates:
        try:
            outcome = self._deescalate_mechanical_issue(issue_number)
        except Exception as exc:  # noqa: BLE001 - containment is deliberate; see docstring
            errors.append({"issue_number": issue_number, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if outcome.get("cap_exhausted"):
            cap_exhausted.append(issue_number)
        elif outcome.get("promoted_to_judgment"):
            promoted.append(outcome)
        elif outcome.get("cleared"):
            cleared.append(outcome)
        else:
            skipped[str(outcome.get("skipped") or "unknown")] += 1

    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        state = arm_deescalation_pass(state, next_deescalation_at)
        state = self.write_gate.record_event(
            state,
            "deescalation_pass_completed",
            {
                "candidates": len(candidates),
                "cleared": cleared,
                "cap_exhausted": cap_exhausted,
                "promoted_to_judgment": promoted,
                "skipped": dict(sorted(skipped.items())),
                "errors": errors,
            },
        )
        self.write_gate.save_state(state)
