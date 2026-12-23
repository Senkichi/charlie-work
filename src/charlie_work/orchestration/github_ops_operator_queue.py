from __future__ import annotations

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from typing import Any
from charlie_work.github import label_names
from charlie_work.instrumentation import query_events
from charlie_work.state import (
    DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS,
    ESCALATION_REASON_CLASS_BY_EVENT_KIND,
    age_days_since,
)


def operator_queue(self) -> CommandResult:
    operator_queue_label = self.config.labels.operator_queue
    issues = self.gh.issue_list(operator_queue_label)
    state = _wf.load_state_locked(self.paths.state_file)
    state_issues = state.get("issues", {})
    if not isinstance(state_issues, dict):
        state_issues = {}

    now = self.host.clock.now()
    escalation_kinds = (
        frozenset(ESCALATION_REASON_CLASS_BY_EVENT_KIND)
        | DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS
    )

    gh_numbers: set[int] = set()
    issues_by_number: dict[int, dict[str, Any]] = {}
    for issue in issues:
        num = issue.get("number")
        if num is not None:
            gh_numbers.add(int(num))
            issues_by_number[int(num)] = issue

    state_numbers = _wf.operator_queue_depth(state)

    all_numbers = sorted(gh_numbers | state_numbers)

    queue: list[dict[str, Any]] = []
    for issue_number in all_numbers:
        tracked_entry = state_issues.get(str(issue_number))
        if not isinstance(tracked_entry, dict):
            tracked_entry = {}

        gh_issue = issues_by_number.get(issue_number, {})

        terminal_since = tracked_entry.get("terminal_since")
        age_days = age_days_since(terminal_since, now=now)

        last_escalation_event: dict[str, Any] | None = None
        events = query_events(
            self.paths.state_file,
            issue_number=issue_number,
        )
        escalation_events = [e for e in events if e.get("kind") in escalation_kinds]
        if escalation_events:
            last_escalation_event = {
                "kind": escalation_events[-1].get("kind"),
                "ts": escalation_events[-1].get("ts"),
            }

        queue.append(
            {
                "number": issue_number,
                "title": gh_issue.get("title"),
                "url": gh_issue.get("url"),
                "labels": sorted(label_names(gh_issue)) if gh_issue else [],
                "reason_class": tracked_entry.get("reason_class"),
                "escalation_reason": tracked_entry.get("escalation_reason"),
                "terminal_since": terminal_since,
                "age_days": age_days,
                "deescalation_cap_notified_at": tracked_entry.get("deescalation_cap_notified_at"),
                "last_escalation_event": last_escalation_event,
            }
        )

    queue.sort(key=lambda e: (e["terminal_since"] is None, e["terminal_since"] or ""))

    return CommandResult(
        True,
        f"operator queue: {len(queue)} issue(s) parked on {operator_queue_label}",
        {"queue": queue, "depth": len(queue)},
    )
