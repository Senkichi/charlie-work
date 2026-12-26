from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from charlie_work.adapters import SessionDispatchResult
from charlie_work.config import (
    DETERMINISTIC_ESCALATION_FAILURE_KINDS,
    DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS,
    PRE_LAUNCH_BLOCKED_ENVIRONMENT_FAILURE_KINDS,
)
from charlie_work.dispatch_selection import (
    _windowed_blocked_environment_at,
    _windowed_foreign_writer_reaps,
    _windowed_redispatch_at,
)
from charlie_work.escalation import _escalate_issue
from charlie_work.labels import TransitionOutcome, TransitionResult
from charlie_work.restart_intensity import (
    Moment,
    Remedy,
    RestartCaps,
    RestartHistory,
    judge_blocked_environment,
    judge_redispatch,
)
from charlie_work.state import (
    clear_dead_worker_failure_kind,
    clear_escalation,
    clear_escalation_on_issue_prs,
)
from charlie_work.worker_pid_stamp import stamp_worker_process
from charlie_work.write_gate import WriteGate, require_write_gate


def launch_base_entry(
    stored: dict[str, Any],
    *,
    issue_number: int,
    title: Any,
    url: Any,
    branch_name: str,
    prompt_path: Any,
) -> dict[str, Any]:
    entry = {
        **stored,
        "number": issue_number,
        "title": title,
        "url": url,
        "branch_name": branch_name,
        "prompt_path": str(prompt_path),
    }
    entry.pop("dispatch_pending_at", None)
    entry.pop("label_error", None)
    return entry


def record_successful_launch(
    entry: dict[str, Any],
    *,
    status: str,
    dispatched_at: str,
    result: SessionDispatchResult | None,
) -> dict[str, Any]:
    entry.pop("orphan_flagged_at", None)
    entry.pop("orphan_drift_fingerprint", None)
    entry.pop("orphan_drift_at", None)
    clear_dead_worker_failure_kind(entry)
    entry["status"] = status
    entry["dispatched_at"] = dispatched_at
    stamp_worker_process(entry, result)
    return entry


def label_error_reason(label_error: dict[str, Any]) -> str:
    edge = label_error.get("edge", "unknown")
    outcome = label_error.get("outcome", "unknown")
    add_failures = label_error.get("add_failures") or []
    remove_failures = label_error.get("remove_failures") or []
    add_labels = [label for _issue, label in add_failures]
    remove_labels = [label for _issue, label in remove_failures]
    parts = [f"label transition '{edge}' {outcome}"]
    if add_labels:
        parts.append(f"add failures: {add_labels}")
    if remove_labels:
        parts.append(f"remove failures: {remove_labels}")
    return "; ".join(parts)


def record_label_error(
    write_gate: WriteGate,
    state: dict[str, Any],
    entry: dict[str, Any],
    result: TransitionResult,
    issue_number: int,
    edge: str,
    *,
    label_errors: list[int],
    label_error_failures: dict[int, str],
) -> None:
    write_gate = require_write_gate(write_gate)
    if result.outcome == TransitionOutcome.APPLIED:
        return
    label_error = {
        "edge": edge,
        "outcome": result.outcome.value,
        "add_failures": result.add_failures,
        "remove_failures": result.remove_failures,
    }
    entry["label_error"] = label_error
    label_errors.append(issue_number)
    label_error_failures[issue_number] = label_error_reason(label_error)
    write_gate.save_state(state)


def _stamp_reap(entry: dict[str, Any], prior_reaps: list[str], now_iso: str) -> None:
    entry["blocked_environment_at"] = []
    entry["foreign_writer_reaps"] = prior_reaps + [now_iso]


def reap_blocked_foreign_writer_at_cap(
    entry: dict[str, Any],
    *,
    prior_reaps: list[str],
    max_reaps: int,
    try_reap: Callable[[], bool],
    now_iso: str,
    issue_number: int,
    failure_kind: str | None,
    pid: int | None,
    blocked_environment_count: int,
) -> dict[str, Any] | None:
    if not (len(prior_reaps) < max_reaps and try_reap()):
        return None
    _stamp_reap(entry, prior_reaps, now_iso)
    return {
        "issue_number": issue_number,
        "failure_kind": failure_kind,
        "pid": pid,
        "blocked_environment_count": blocked_environment_count,
        "foreign_writer_reap_count": len(prior_reaps) + 1,
    }


def stamp_pre_claim_reap(
    entry: dict[str, Any],
    *,
    prior_reaps: list[str],
    now_iso: str,
    issue_number: int,
    pid: int | None,
    blocked_environment_count: int,
) -> dict[str, Any]:
    _stamp_reap(entry, prior_reaps, now_iso)
    return {
        "issue_number": issue_number,
        "pid": pid,
        "blocked_environment_count": blocked_environment_count,
        "foreign_writer_reap_count": len(prior_reaps) + 1,
    }


@dataclass(frozen=True)
class LaunchFailureOutcome:
    state: dict[str, Any]
    entry: dict[str, Any]
    status: str
    reason_class: str | None


def _seat(
    state: dict[str, Any], entry: dict[str, Any], issue_number: int, *, restored_status: str
) -> None:
    entry["status"] = restored_status
    entry["dispatched_at"] = None
    state["issues"][str(issue_number)] = entry


def record_failed_launch(
    write_gate: WriteGate,
    state: dict[str, Any],
    entry: dict[str, Any],
    *,
    failed_result: SessionDispatchResult | None,
    issue_number: int,
    now: datetime,
    window_minutes: int,
    max_auto_redispatch: int,
    max_reaps: int,
    try_reap: Callable[[], bool],
    recent_attempts: Callable[[list[str]], list[str]] | None,
    rework: bool,
    save_inline: bool,
    clear_stale_escalation: bool,
    escalation_carries_entry: bool,
    z_stamps: bool,
    restored_status: str,
    previous_status: str,
    cap_reason: str,
) -> LaunchFailureOutcome:
    write_gate = require_write_gate(write_gate)
    failure_kind = failed_result.failure_kind if failed_result is not None else None
    if failure_kind in PRE_LAUNCH_BLOCKED_ENVIRONMENT_FAILURE_KINDS:
        return _record_blocked_environment(
            write_gate,
            state,
            entry,
            failed_result=failed_result,
            failure_kind=failure_kind,
            issue_number=issue_number,
            now=now,
            window_minutes=window_minutes,
            max_auto_redispatch=max_auto_redispatch,
            max_reaps=max_reaps,
            try_reap=try_reap,
            rework=rework,
            save_inline=save_inline,
            clear_stale_escalation=clear_stale_escalation,
            escalation_carries_entry=escalation_carries_entry,
            restored_status=restored_status,
            previous_status=previous_status,
        )
    return _record_generic_failure(
        write_gate,
        state,
        entry,
        failure_kind=failure_kind,
        issue_number=issue_number,
        now=now,
        window_minutes=window_minutes,
        max_auto_redispatch=max_auto_redispatch,
        max_reaps=max_reaps,
        recent_attempts=recent_attempts,
        rework=rework,
        save_inline=save_inline,
        clear_stale_escalation=clear_stale_escalation,
        escalation_carries_entry=escalation_carries_entry,
        z_stamps=z_stamps,
        restored_status=restored_status,
        cap_reason=cap_reason,
    )


def _record_blocked_environment(
    write_gate: WriteGate,
    state: dict[str, Any],
    entry: dict[str, Any],
    *,
    failed_result: SessionDispatchResult | None,
    failure_kind: str | None,
    issue_number: int,
    now: datetime,
    window_minutes: int,
    max_auto_redispatch: int,
    max_reaps: int,
    try_reap: Callable[[], bool],
    rework: bool,
    save_inline: bool,
    clear_stale_escalation: bool,
    escalation_carries_entry: bool,
    restored_status: str,
    previous_status: str,
) -> LaunchFailureOutcome:
    now_iso = now.isoformat().replace("+00:00", "Z")
    blocked_environment_at = _windowed_blocked_environment_at(
        entry, window_minutes=window_minutes
    ) + [now_iso]
    blocking_error = failed_result.error if failed_result else None
    entry["blocked_environment_at"] = blocked_environment_at
    prior_reaps = _windowed_foreign_writer_reaps(entry, window_minutes=window_minutes)
    caps = RestartCaps(
        max_auto_redispatch=max_auto_redispatch,
        max_foreign_writer_reaps=max_reaps,
        window_minutes=window_minutes,
    )
    history = RestartHistory(
        blocked_environment_at=tuple(blocked_environment_at),
        foreign_writer_reaps=tuple(prior_reaps),
    )
    verdict = judge_blocked_environment(history, caps, moment=Moment.AFTER_THIS_ATTEMPT)
    if verdict is not None:
        if verdict.remedy is Remedy.REAP_FOREIGN_WRITER:
            reap_event = reap_blocked_foreign_writer_at_cap(
                entry,
                prior_reaps=prior_reaps,
                max_reaps=max_reaps,
                try_reap=try_reap,
                now_iso=now_iso,
                issue_number=issue_number,
                failure_kind=failure_kind,
                pid=failed_result.pid if failed_result else None,
                blocked_environment_count=len(blocked_environment_at),
            )
        else:
            reap_event = None
        if reap_event is not None:
            if clear_stale_escalation:
                clear_escalation(entry)
                clear_escalation_on_issue_prs(state, issue_number)
            if save_inline:
                _seat(state, entry, issue_number, restored_status=restored_status)
            state = write_gate.record_event(  # event-consumer: audit-only -- records a foreign-writer reap (issue #1423) already enforced by the blocked_environment_at reset and foreign_writer_reaps counter; consumed by tests/test_charlie_work.py regression tests.
                state,
                "rework_dispatch_blocked_environment_reaped"
                if rework
                else "dispatch_blocked_environment_reaped",
                reap_event,
            )
            if save_inline:
                write_gate.save_state(state)
            return LaunchFailureOutcome(state, entry, restored_status, None)
        state = _escalate_issue(
            state,
            issue_number,
            reason="dispatch_blocked_environment",
            reason_class="mechanical",
            issue_extra=entry
            if escalation_carries_entry
            else {"blocked_environment_at": blocked_environment_at, "dispatched_at": None},
        )
        entry = state["issues"][str(issue_number)]
        state = write_gate.record_event(
            state,
            "session_failed_escalated",
            {
                "issue_number": issue_number,
                "previous_status": previous_status,
                "reason": "dispatch_blocked_environment",
                "failure_kind": failure_kind,
                "blocking_error": blocking_error,
                "blocked_environment_count": len(blocked_environment_at),
            },
        )
        if save_inline:
            write_gate.save_state(state)
        return LaunchFailureOutcome(state, entry, "escalated", "mechanical")
    if clear_stale_escalation:
        clear_escalation(entry)
        clear_escalation_on_issue_prs(state, issue_number)
    if save_inline:
        _seat(state, entry, issue_number, restored_status=restored_status)
    state = write_gate.record_event(  # event-consumer: audit-only -- records a pre-launch environment block (issue #1393) already enforced by the blocked_environment_at counter and the dispatch_blocked_environment escalation; consumed by tests/test_charlie_work.py regression tests.
        state,
        "rework_dispatch_blocked_environment" if rework else "dispatch_blocked_environment",
        {
            "issue_number": issue_number,
            "failure_kind": failure_kind,
            "blocking_error": blocking_error,
            "blocked_environment_count": len(blocked_environment_at),
        },
    )
    if save_inline:
        write_gate.save_state(state)
    return LaunchFailureOutcome(state, entry, restored_status, None)


def _record_generic_failure(
    write_gate: WriteGate,
    state: dict[str, Any],
    entry: dict[str, Any],
    *,
    failure_kind: str | None,
    issue_number: int,
    now: datetime,
    window_minutes: int,
    max_auto_redispatch: int,
    max_reaps: int,
    recent_attempts: Callable[[list[str]], list[str]] | None,
    rework: bool,
    save_inline: bool,
    clear_stale_escalation: bool,
    escalation_carries_entry: bool,
    z_stamps: bool,
    restored_status: str,
    cap_reason: str,
) -> LaunchFailureOutcome:
    stamp = now.isoformat()
    if z_stamps:
        stamp = stamp.replace("+00:00", "Z")
    if rework:
        attempts = _windowed_redispatch_at(entry, window_minutes=window_minutes) + [stamp]
        recent = attempts
    else:
        attempts = list(entry.get("dispatch_failed_at") or [])
        attempts.append(stamp)
        recent = recent_attempts(attempts) if recent_attempts is not None else attempts
        entry["dispatch_failed_at"] = attempts
    terminal_failure = failure_kind in DETERMINISTIC_ESCALATION_FAILURE_KINDS
    deterministic_judgment = failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
    immediate_escalation = terminal_failure or deterministic_judgment
    caps = RestartCaps(
        max_auto_redispatch=max_auto_redispatch,
        max_foreign_writer_reaps=max_reaps,
        window_minutes=window_minutes,
    )
    if (
        judge_redispatch(
            len(recent),
            caps,
            moment=Moment.AFTER_THIS_ATTEMPT,
            failure_kind=failure_kind,
        )
        is not None
    ):
        reason = failure_kind if immediate_escalation else cap_reason
        reason_class = "judgment" if deterministic_judgment else "mechanical"
        state = _escalate_issue(
            state,
            issue_number,
            reason=reason,
            reason_class=reason_class,
            issue_extra=entry
            if escalation_carries_entry
            else {"redispatch_at": attempts, "dispatched_at": None},
        )
        entry = state["issues"][str(issue_number)]
        if save_inline:
            write_gate.save_state(state)
        return LaunchFailureOutcome(state, entry, "escalated", reason_class)
    if clear_stale_escalation:
        clear_escalation(entry)
        clear_escalation_on_issue_prs(state, issue_number)
    if rework:
        entry["redispatch_at"] = attempts
    if save_inline:
        _seat(state, entry, issue_number, restored_status=restored_status)
        write_gate.save_state(state)
    return LaunchFailureOutcome(state, entry, restored_status, None)
