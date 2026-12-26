from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.local_gate.model import GateCounters, counter_updates
from charlie_work.local_lane import local_pr_dict

_LOCAL_MERGE_REWORK_CAPS: dict[str, tuple[str, str]] = {
    "merge_conflict": (
        "local_merge_conflict_rework_attempts",
        "max_conflict_rework_attempts",
    ),
    "suite_failed": (
        "local_suite_failed_rework_attempts",
        "max_rework_cycles",
    ),
}

_LOCAL_MERGE_REWORK_CAP_REASON = "local_merge_rework_cap_exceeded"


def _local_route_merge_rework(
    self,
    pr_number: int,
    issue_number: int,
    record: dict[str, Any],
    decision: dict[str, Any],
    *,
    reason: str,
    note: str,
) -> str:
    counter_key, budget_attr = _LOCAL_MERGE_REWORK_CAPS[reason]
    cap = int(getattr(self.config.review, budget_attr))
    snapshot = _wf.load_state_locked(self.paths.state_file)
    attempts = (
        int(((snapshot.get("prs") or {}).get(str(pr_number)) or {}).get(counter_key) or 0) + 1
    )
    if cap > 0 and attempts >= cap:
        self._local_merge_rework_escalate(
            pr_number,
            issue_number,
            reason=reason,
            counter_key=counter_key,
            attempts=attempts,
            cap=cap,
            note=note,
        )
        return "escalated"
    pr = local_pr_dict(record)
    label_error = self._route_to_rework(
        pr,
        issue_number,
        decision,
        note,
        (
            "merge_conflict_rework_requested"
            if reason == "merge_conflict"
            else "local_suite_failed"
        ),
        extra_payload={"local": True, "reason": reason, "attempts": attempts},
        extra_state={
            counter_key: attempts,
            "local_merge_rework_reason": reason,
            **counter_updates(GateCounters()),
        },
    )
    if label_error:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            issue_entry = state["issues"].get(str(issue_number), {})
            state["issues"][str(issue_number)] = {
                **issue_entry,
                "number": issue_number,
                "label_error": label_error,
            }
            self.write_gate.save_state(state)
    return "rework"


def _local_merge_rework_escalate(
    self,
    pr_number: int,
    issue_number: int,
    *,
    reason: str,
    counter_key: str,
    attempts: int,
    cap: int,
    note: str,
) -> None:
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = _wf._escalate_issue(
            state,
            issue_number,
            reason=_LOCAL_MERGE_REWORK_CAP_REASON,
            reason_class="mechanical",
            pr_number=pr_number,
            pr_extra={
                counter_key: attempts,
                "local_merge_rework_reason": reason,
            },
        )
        state = self._record_event(
            state,
            "local_merge_rework_escalated",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "reason": reason,
                "escalation_reason": _LOCAL_MERGE_REWORK_CAP_REASON,
                "attempts": attempts,
                "cap": cap,
                "detail": _wf._truncate_for_event(note),
            },
            level="error",
        )
        self.write_gate.save_state(state)
    self.write_gate.transition(
        self.gh,
        self.config.labels,
        issue_number,
        _wf._escalation_edge("escalated", "mechanical"),
    )
