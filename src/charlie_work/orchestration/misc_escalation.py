from __future__ import annotations

import charlie_work.workflow as _wf
import logging
from typing import Any

from charlie_work.escalation import (
    _escalated_label_needs_repair,
    _escalation_edge,
    _escalation_label,
    _repair_reason_class,
)
from charlie_work.github import label_names
from charlie_work.labels import TransitionOutcome
from charlie_work.state import SINK_STATUSES


def _repair_escalated_labels(self) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "issue_numbers": [],
        "failures": [],
        "errored": [],
        "deferred": 0,
    }
    if self.dry_run:
        return empty
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        subjects = [
            (pr_number, issue_number)
            for pr_number, issue_number in _wf._collect_escalated_label_subjects(state)
            if _escalated_label_needs_repair(state, pr_number=pr_number, issue_number=issue_number)
        ]
    if not subjects:
        return empty
    cap = self.config.runtime.escalated_label_repair_max_per_pass
    deferred = 0
    if cap > 0 and len(subjects) > cap:
        deferred = len(subjects) - cap
        subjects = subjects[:cap]

    outcomes: list[tuple[int, dict[str, Any] | None]] = []
    errored: list[int] = []
    for pr_number, issue_number in subjects:
        with _wf.state_lock(self.paths.state_file):
            fresh = _wf.load_state(self.paths.state_file)
        if not _escalated_label_needs_repair(
            fresh, pr_number=pr_number, issue_number=issue_number
        ):
            continue
        try:
            fresh_issue_entry = fresh.get("issues", {}).get(str(issue_number), {})
            issue_status = fresh_issue_entry.get("status")
            if issue_status not in SINK_STATUSES:
                continue
            repair_reason_class = _repair_reason_class(fresh_issue_entry)
            edge = _escalation_edge(issue_status, repair_reason_class)
            expected_label = _escalation_label(self.config.labels, edge)
            issue_view = self.gh.issue_view(int(issue_number))
            if expected_label is not None and expected_label in label_names(issue_view):
                outcomes.append((int(issue_number), None))
                continue
            result = _wf.transition(
                self.gh,
                self.config.labels,
                int(issue_number),
                edge,
                state_path=self.paths.state_file,
                repo=self.repo_root.name,
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "escalated label repair for issue %s deferred (GitHub fetch "
                "failed); will retry next pass",
                issue_number,
                exc_info=True,
            )
            errored.append(int(issue_number))
            continue
        if result.outcome == TransitionOutcome.APPLIED:
            outcomes.append((int(issue_number), None))
        else:
            outcomes.append(
                (
                    int(issue_number),
                    {
                        "edge": edge,
                        "outcome": result.outcome.value,
                        "add_failures": result.add_failures,
                        "remove_failures": result.remove_failures,
                    },
                )
            )
    if not outcomes and not errored:
        return {**empty, "deferred": deferred}
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        for issue_number, label_error in outcomes:
            entry = state["issues"].get(str(issue_number), {})
            state["issues"][str(issue_number)] = {
                **(entry if isinstance(entry, dict) else {}),
                "number": issue_number,
                "label_error": label_error,
            }
        summary = {
            "issue_numbers": [i for i, _ in outcomes],
            "failures": [i for i, e in outcomes if e is not None],
            "errored": errored,
            "deferred": deferred,
        }
        state = _wf.append_event(
            state,
            "escalated_label_repaired",
            summary,
            state_path=self.paths.state_file,
            level="warning" if (errored or summary["failures"]) else None,
        )
        _wf.save_state(self.paths.state_file, state)
    return summary
