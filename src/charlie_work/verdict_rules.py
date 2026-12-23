from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from charlie_work import rescue as rescue_helpers
from charlie_work.labels import TransitionOutcome
from charlie_work.review_claim import VerdictRecorded, step
from charlie_work.unescalate_reset_fields import UNESCALATE_RELEASED_HEAD_KEY


def _workflow() -> Any:
    import charlie_work.workflow as wf

    return wf


@dataclass(frozen=True)
class ReworkOutcome:
    escalated: bool
    rescue_dispatched: bool
    request_changes_count: int
    rework_summary: str


@dataclass(frozen=True)
class LabelEdge:
    skip_issue_closed: bool
    edge: str | None
    error_edge: str | None


def decide_rework(
    *,
    decision: str,
    reviewed_head_sha: str,
    prior_head_sha: str | None,
    prior_count: int,
    max_rework_cycles: int,
    rescue_enabled: bool,
    rescue_attempted: bool,
    summary_text: str,
) -> ReworkOutcome:
    request_changes_count = prior_count
    escalated = False
    rescue_dispatched = False
    rework_summary: str = ""
    if decision == "request_changes":
        head_advanced = reviewed_head_sha != prior_head_sha
        if head_advanced:
            escalated = request_changes_count >= max_rework_cycles
            if escalated and rescue_enabled and not rescue_attempted:
                escalated = False
                rescue_dispatched = True
            if not escalated:
                request_changes_count += 1
        if not escalated:
            rework_summary = (
                rescue_helpers.build_rescue_rework_summary("rework_cycle_cap", summary_text)
                if rescue_dispatched
                else summary_text
            )
    return ReworkOutcome(escalated, rescue_dispatched, request_changes_count, rework_summary)


def escalation_reason(decision: str, escalated: bool) -> str | None:
    return (
        "max_rework_cycles_exceeded"
        if (decision == "request_changes" and escalated)
        else ("review_blocked" if decision == "blocked" else None)
    )


def record_verdict(
    write_gate: Any,
    state: dict[str, Any],
    *,
    pr_number: int,
    issue_number: int | None,
    decision: str,
    outcome: ReworkOutcome,
    pr_state: dict[str, Any],
    decision_path: str,
    reviewed_head_sha: str,
    reviewed_patch_id: str,
    verdict_provenance: str,
    session_metrics: dict[str, Any] | None,
    summary_text: str,
    required_changes: list[str],
    findings_channel: str | None,
    reclassified_human_call: tuple[str, str] | None,
    record_extras: Mapping[str, Any],
    event_extras: Mapping[str, Any],
    utc_now: Callable[[], str],
) -> dict[str, Any]:
    escalated = outcome.escalated
    pr_escalation_reason = escalation_reason(decision, escalated)
    rescue_fields = (
        rescue_helpers.build_rescue_dataclass_kwargs("rework_cycle_cap")
        if outcome.rescue_dispatched
        else {}
    )
    if outcome.rescue_dispatched:
        rescue_fields["rescue_dispatched_at"] = utc_now()
    pr_record = {
        **pr_state,
        "number": pr_number,
        "issue_number": issue_number,
        "decision": decision,
        "decision_path": decision_path,
        "reviewed_head_sha": reviewed_head_sha,
        "reviewed_patch_id": reviewed_patch_id,
        **record_extras,
        "carried_forward_from": [],
        "request_changes_count": outcome.request_changes_count,
        "status": "escalated" if escalated else decision,
        "consecutive_failed_merge_attempts": 0,
        **rescue_fields,
        **step(pr_state, VerdictRecorded()).fields,
        "review_session_metrics": (
            session_metrics
            if session_metrics is not None
            else pr_state.get("review_session_metrics")
        ),
        **(
            {"escalation_reason": pr_escalation_reason} if pr_escalation_reason is not None else {}
        ),
    }
    pr_record.pop(UNESCALATE_RELEASED_HEAD_KEY, None)
    state["prs"][str(pr_number)] = pr_record
    wf = _workflow()
    if issue_number is not None:
        if decision == "request_changes":
            if not escalated:
                issue_entry = {
                    **(state["issues"].get(str(issue_number)) or {}),
                    "number": issue_number,
                    "status": "rework_requested",
                    "merge_alert": "OK",
                }
                wf.clear_escalation(issue_entry)
                wf.clear_escalation_on_issue_prs(state, issue_number)
                prior_patch_id = pr_state.get("reviewed_patch_id")
                content_advanced = bool(reviewed_patch_id) and reviewed_patch_id != prior_patch_id
                if content_advanced and verdict_provenance in wf.NO_OP_RESET_PROVENANCES:
                    issue_entry["no_op_checkpoint_at"] = utc_now()
                state["issues"][str(issue_number)] = issue_entry
            else:
                state = wf._escalate_issue(
                    state,
                    issue_number,
                    reason="max_rework_cycles_exceeded",
                    reason_class="mechanical",
                )
        elif decision == "approved":
            issue_entry = {
                **(state["issues"].get(str(issue_number)) or {}),
                "number": issue_number,
                "status": "approved",
                "merge_alert": "OK",
            }
            wf.clear_escalation(issue_entry)
            wf.clear_escalation_on_issue_prs(state, issue_number)
            state["issues"][str(issue_number)] = issue_entry
            state["issues"][str(issue_number)].pop("worker_pid", None)
            state["issues"][str(issue_number)].pop("worker_process_start_time", None)
        elif decision == "blocked":
            state = wf._escalate_issue(
                state,
                issue_number,
                reason="review_blocked",
                reason_class="judgment",
                status="blocked",
            )
            state["issues"][str(issue_number)].pop("worker_pid", None)
            state["issues"][str(issue_number)].pop("worker_process_start_time", None)
    event_payload: dict[str, Any] = {
        "pr_number": pr_number,
        "issue_number": issue_number,
        "decision": decision,
        "escalated": escalated,
        "verdict_provenance": verdict_provenance,
        "summary": wf._truncate_for_event(summary_text),
        "required_changes": wf._truncate_for_event(
            "\n".join(str(item) for item in required_changes)
        ),
    }
    if session_metrics is not None:
        event_payload["session_metrics"] = session_metrics
    if findings_channel is not None:
        event_payload["findings_channel"] = findings_channel
    event_payload.update(event_extras)
    state = write_gate.record_event(state, "record_review", event_payload)
    if reclassified_human_call is not None:
        matched_item, matched_marker = reclassified_human_call
        state = write_gate.record_event(
            state,
            "review_decision_reclassified_blocked",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "original_decision": "request_changes",
                "matched_item": matched_item,
                "matched_marker": matched_marker,
            },
        )
    if findings_channel == "vacuous":
        state = write_gate.record_event(
            state,
            "required_changes_vacuous",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "decision": decision,
            },
        )
    if outcome.rescue_dispatched:
        state = write_gate.record_event(
            state,
            "rescue_dispatched",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "cause": "rework_cycle_cap",
            },
        )
    return state


def choose_label_edge(
    gh: Any, issue_number: int, *, decision: str, escalated: bool
) -> LabelEdge | None:
    wf = _workflow()
    if decision == "request_changes":
        issue_is_closed = False
        try:
            linked_issue = gh.issue_view(issue_number)
            issue_is_closed = str(linked_issue.get("state") or "OPEN").upper() == "CLOSED"
        except Exception:
            pass
        if issue_is_closed:
            return LabelEdge(True, None, None)
        target = (
            wf._escalation_edge("escalated", "mechanical") if escalated else "rework_requested"
        )
        return LabelEdge(False, target, target)
    if decision == "blocked":
        return LabelEdge(False, wf._escalation_edge("blocked", "judgment"), "blocked")
    if decision == "approved":
        return LabelEdge(False, "review_approved", "review_approved")
    return None


def label_error(edge: str | None, result: Any) -> dict[str, Any] | None:
    if result.outcome == TransitionOutcome.APPLIED:
        return None
    return {
        "edge": edge,
        "outcome": result.outcome.value,
        "add_failures": result.add_failures,
        "remove_failures": result.remove_failures,
    }
