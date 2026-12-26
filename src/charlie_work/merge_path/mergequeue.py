from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .human_block import human_block_gate
from .model import (
    AccountingFacts,
    Admission,
    HoldFacts,
    PersistedPr,
    Readiness,
)
from .rules import CHECK_ROUTE_EXCLUDED_STATUSES


def is_already_in_mergequeue(persisted: PersistedPr | None, admission: Admission) -> bool:
    status = persisted.status if persisted is not None else None
    return status == "mergequeue" and not admission.mergequeue_label_reverted


def merge_entry(readiness: Readiness, holds: HoldFacts) -> tuple[bool, bool]:
    can_merge = readiness.gate.can_merge
    escalated = can_merge and (holds.pr_escalated or holds.issue_escalated)
    enter = (
        can_merge
        and holds.should_merge
        and not escalated
        and not readiness.human_merge_hold
        and not readiness.human_merge_check_unavailable
    )
    return escalated, enter


def merge_hold_read_needed(
    readiness: Readiness, holds: HoldFacts, *, require_label: bool = True
) -> bool:
    _, enter = merge_entry(readiness, holds)
    return bool(enter and (holds.config.mergequeue_label or not require_label))


def mergequeue_stamp_needs_now(
    locked: PersistedPr, merged: bool, live_head_sha: str | None
) -> bool:
    status = "merged" if merged else locked.status
    if status != "mergequeue" or not live_head_sha:
        return False
    return not (locked.mergequeue_head_sha == live_head_sha and bool(locked.mergequeue_since))


def is_counted_queue_revert(
    admission: Admission, *, can_merge: bool, live_head_sha: str | None
) -> bool:
    return (
        admission.mergequeue_label_reverted
        and can_merge
        and not admission.self_revoked_stale_head
        and admission.mergequeue_revoked_reason is None
        and bool(live_head_sha)
    )


def mergequeue_re_add_pending(readiness: Readiness, holds: HoldFacts) -> bool:
    read_needed = merge_hold_read_needed(readiness, holds)
    _, enter = merge_entry(readiness, holds)
    return bool(
        read_needed
        and holds.merge_hold is False
        and not holds.merge_hold_unavailable
        and not human_block_gate(enter, holds).held
    )


def mergequeue_requeue_count(
    persisted: PersistedPr | None,
    admission: Admission,
    can_merge: bool,
    live_head_sha: str | None,
    *,
    re_add_pending: bool,
) -> int:
    base = 0
    if (
        persisted is not None
        and live_head_sha
        and persisted.mergequeue_requeues_head_sha == live_head_sha
    ):
        try:
            base = int(persisted.mergequeue_requeues)
        except (TypeError, ValueError):
            base = 0
    counted_revert = re_add_pending and is_counted_queue_revert(
        admission, can_merge=can_merge, live_head_sha=live_head_sha
    )
    return base + (1 if counted_revert else 0)


@dataclass(frozen=True)
class RequeueGate:
    requeues: int
    capped: bool
    rework: bool


def requeue_gate(readiness: Readiness, holds: HoldFacts, *, re_add_pending: bool) -> RequeueGate:
    cfg = holds.config
    adm = readiness.branch.admission
    can_merge = readiness.gate.can_merge
    escalated, enter = merge_entry(readiness, holds)
    requeues = mergequeue_requeue_count(
        holds.persisted,
        adm,
        can_merge,
        holds.live_head_sha,
        re_add_pending=re_add_pending,
    )
    cap = cfg.mergequeue_requeue_cap
    capped = bool(
        cfg.mergequeue_label
        and holds.should_merge
        and not escalated
        and not human_block_gate(enter, holds).held
        and can_merge
        and holds.live_head_sha
        and cap > 0
        and requeues >= cap
    )
    rework = (
        capped
        and readiness.issue_number is not None
        and not readiness.human_merge_hold
        and not readiness.human_merge_check_unavailable
        and holds.issue_status not in CHECK_ROUTE_EXCLUDED_STATUSES
    )
    return RequeueGate(requeues=requeues, capped=capped, rework=rework)


@dataclass(frozen=True)
class RequeueDelta:
    requeues: int | None
    head_sha: str | None
    capped_payload: Mapping[str, Any] | None


def requeue_accounting(
    adm: Admission, can_merge: bool, facts: AccountingFacts, *, re_add_wanted: bool
) -> RequeueDelta:
    if not re_add_wanted or not is_counted_queue_revert(
        adm, can_merge=can_merge, live_head_sha=facts.live_head_sha
    ):
        return RequeueDelta(requeues=None, head_sha=None, capped_payload=None)
    locked_head = facts.locked.mergequeue_requeues_head_sha
    try:
        base = int(facts.locked.mergequeue_requeues)
    except (TypeError, ValueError):
        base = 0
    requeues = (base if locked_head == facts.live_head_sha else 0) + 1
    cap = facts.config.mergequeue_requeue_cap
    payload: Mapping[str, Any] | None = None
    if cap > 0 and requeues == cap:
        payload = {
            "pr_number": facts.pr_number,
            "issue_number": facts.issue_number,
            "head_sha": facts.live_head_sha,
            "requeues": requeues,
            "cap": cap,
            "mergequeue_label": facts.config.mergequeue_label,
        }
    return RequeueDelta(requeues=requeues, head_sha=facts.live_head_sha, capped_payload=payload)
