from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .config import LabelConfig
from .labels import TransitionOutcome, TransitionResult, _edges
from .state import (
    ESCALATION_REASON_CLASSES,
    PASSIVE_OPEN_STATUS,
    SINK_STATUSES,
    escalation_reason_class,
    load_state,
    state_lock,
    utc_now,
)

if TYPE_CHECKING:
    from .write_gate import WriteGate

_MECHANICAL_ESCALATION_EDGES: MappingProxyType[str, str] = MappingProxyType(
    {
        "escalated": "operator_queued",
        "redispatch_escalated": "redispatch_operator_queued",
    }
)


def _escalation_edge(edge: str, reason_class: str) -> str:
    escalation_reason_class(reason_class)
    if reason_class == "mechanical":
        return _MECHANICAL_ESCALATION_EDGES.get(edge, edge)
    return edge


def _escalation_label(labels: LabelConfig, edge: str) -> str | None:
    add, _ = _edges(labels)[edge]
    return add[0] if add else None


def _repair_reason_class(issue_entry: dict[str, Any] | None) -> str:
    if not isinstance(issue_entry, dict):
        return "judgment"
    if issue_entry.get("deescalation_cap_notified_at"):
        return "judgment"
    raw = issue_entry.get("reason_class")
    return raw if raw in ESCALATION_REASON_CLASSES else "judgment"


def _escalation_flags(
    pr_state: dict[str, Any], issue_state: dict[str, Any] | None
) -> tuple[bool, bool]:
    pr_escalated = pr_state.get("status") == "escalated"
    issue_escalated = issue_state is not None and issue_state.get("status") == "escalated"
    return pr_escalated, issue_escalated


def _stale_template_warning_suppressed(
    pr_state: dict[str, Any], issue_state: dict[str, Any] | None
) -> bool:
    pr_escalated, issue_escalated = _escalation_flags(pr_state, issue_state)
    return (
        pr_escalated
        or issue_escalated
        or pr_state.get("status") in SINK_STATUSES
        or (isinstance(issue_state, dict) and issue_state.get("status") in SINK_STATUSES)
        or (
            pr_state.get("status") == "janitor_blocked"
            and bool(pr_state.get("is_missing_checks_only_block"))
        )
    )


def _deescalation_skip(reason: str, issue_number: int) -> dict[str, Any]:
    return {"skipped": reason, "issue_number": issue_number}


def _record_issue_label_error(
    state_file: Path,
    write_gate: WriteGate,
    issue_number: int,
    edge: str,
    result: TransitionResult,
) -> None:
    if result.outcome == TransitionOutcome.APPLIED:
        return
    issue_key = str(issue_number)
    with state_lock(state_file):
        state = load_state(state_file)
        entry = state["issues"].get(issue_key, {})
        state["issues"][issue_key] = {
            **(entry if isinstance(entry, dict) else {}),
            "number": issue_number,
            "label_error": {
                "edge": edge,
                "outcome": result.outcome.value,
                "add_failures": result.add_failures,
                "remove_failures": result.remove_failures,
            },
        }
        write_gate.save_state(state)


def _escalate_issue(
    state: dict[str, Any],
    issue_number: int | None,
    *,
    reason: str,
    reason_class: str,
    status: str = "escalated",
    pr_number: int | None = None,
    issue_extra: dict[str, Any] | None = None,
    pr_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status == "blocked" and reason_class != "judgment":
        raise ValueError(
            f"_escalate_issue: status='blocked' requires reason_class="
            f"'judgment' (got {reason_class!r}) -- see issue #1765 finding 5"
        )
    state.setdefault("issues", {})
    state.setdefault("prs", {})

    def _append_seen(entry: dict[str, Any], r: str) -> list[str]:
        seen = list(entry.get("escalation_reasons_seen") or [])
        if r not in seen:
            seen.append(r)
        entry["escalation_reasons_seen"] = seen
        return seen

    if issue_number is not None:
        issue_key = str(issue_number)
        prior_issue = state["issues"].get(issue_key, {})
        prior_seen = prior_issue.get("escalation_reasons_seen") or []
        fresh_episode = reason not in prior_seen
        issue_entry: dict[str, Any] = {
            **prior_issue,
            "number": issue_number,
            "status": status,
            "escalation_reason": reason,
            "reason_class": escalation_reason_class(reason_class),
            "merge_alert": "OK",
        }
        if issue_extra:
            issue_entry.update(issue_extra)
        issue_entry["status"] = status
        issue_entry["escalation_reason"] = reason
        issue_entry["reason_class"] = escalation_reason_class(reason_class)
        issue_entry["merge_alert"] = "OK"
        _append_seen(issue_entry, reason)
        if fresh_episode:
            issue_entry["terminal_since"] = utc_now()
        else:
            issue_entry["terminal_since"] = prior_issue.get("terminal_since") or utc_now()
        state["issues"][issue_key] = issue_entry

    if pr_number is not None:
        pr_key = str(pr_number)
        pr_entry: dict[str, Any] = {**state["prs"].get(pr_key, {})}
        if pr_extra:
            pr_entry.update(pr_extra)
        pr_entry["number"] = pr_number
        if issue_number is not None:
            pr_entry["issue_number"] = issue_number
        pr_entry["status"] = status
        pr_entry["escalation_reason"] = reason
        _append_seen(pr_entry, reason)
        state["prs"][pr_key] = pr_entry

    return state


def _escalated_label_needs_repair(
    state: dict[str, Any],
    *,
    pr_number: int | None,
    issue_number: int | None,
) -> bool:
    if issue_number is None:
        return False
    pr_entry = state.get("prs", {}).get(str(pr_number), {}) if pr_number is not None else {}
    issue_entry = state.get("issues", {}).get(str(issue_number), {})
    if not isinstance(pr_entry, dict):
        pr_entry = {}
    if not isinstance(issue_entry, dict):
        issue_entry = {}
    if (
        pr_entry.get("status") not in SINK_STATUSES
        and issue_entry.get("status") not in SINK_STATUSES
    ):
        return False
    return not ("label_error" in issue_entry and issue_entry["label_error"] is None)


def _collect_escalated_label_subjects(
    state: dict[str, Any],
) -> list[tuple[int | None, int]]:
    subjects: dict[int, int | None] = {}
    prs = state.get("prs", {})
    if isinstance(prs, dict):
        for pr_key, pr_entry in prs.items():
            if not isinstance(pr_entry, dict) or pr_entry.get("status") not in SINK_STATUSES:
                continue
            issue_number = pr_entry.get("issue_number")
            if issue_number is None:
                continue
            try:
                subjects[int(issue_number)] = int(pr_key)
            except (TypeError, ValueError):
                continue
    issues = state.get("issues", {})
    if isinstance(issues, dict):
        for issue_key, issue_entry in issues.items():
            if not isinstance(issue_entry, dict) or issue_entry.get("status") not in SINK_STATUSES:
                continue
            try:
                issue_number = int(issue_key)
            except (TypeError, ValueError):
                continue
            subjects.setdefault(issue_number, None)
    return [(pr_number, issue_number) for issue_number, pr_number in sorted(subjects.items())]


def _worker_launched_before_cap_escalation(state: dict[str, Any], issue_number: int) -> bool:
    issue_state = state.get("issues", {}).get(str(issue_number), {})
    return bool(issue_state.get("dispatched_at"))


def _cap_escalation_pr_extra(
    attempts_key: str, attempts: int, worker_launched: bool, head_sha: str | None = None
) -> dict[str, Any]:
    extra: dict[str, Any] = {
        attempts_key: attempts,
        "last_rework_failure_kind": None,
        "last_rework_was_startup_death": False,
        "worker_launched": worker_launched,
    }
    if head_sha:
        extra[f"{attempts_key}_escalated_head"] = head_sha
    return extra


def _reset_linked_pr_status_to_passive_open(fresh_state: dict[str, Any], pr_number: int) -> None:
    pr_entry = fresh_state.get("prs", {}).get(str(pr_number))
    if isinstance(pr_entry, dict):
        if pr_entry.get("status") not in ("merged", "closed"):
            pr_entry["status"] = PASSIVE_OPEN_STATUS


def _strip_active_and_flag_human_needed(
    gh: Any,
    config: Any,
    issue_number: int,
    active_labels: set[str],
    issue_labels: set[str],
    *,
    write_gate: WriteGate,
) -> bool:
    result = write_gate.apply_issue_labels(
        gh,
        config.labels,
        issue_number,
        add=(config.labels.human_needed,)
        if config.labels.human_needed not in issue_labels
        else (),
        remove=sorted(active_labels),
        to_state="human_needed",
        cause="escalated",
    )
    return result.ok
