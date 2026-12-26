from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from .role_quota_ledger import RESTRICTING_FAILURE_KINDS
from .throttle_signatures import PROVIDER_THROTTLE_FAILURE_KINDS
from .write_gate import WriteGate, require_write_gate

PROVIDER_THROTTLE_EXEMPT_KINDS: frozenset[str] = (
    RESTRICTING_FAILURE_KINDS | PROVIDER_THROTTLE_FAILURE_KINDS
)
EXEMPTION_EVENT_KIND = "rework_attempt_exempted_provider_throttle"
PROVIDER_THROTTLE_EXEMPTION = "provider_throttle"
STARTUP_DEATH_EXEMPTION = "startup_death"


def is_provider_throttle_rework_death(failure_kind: str | None) -> bool:
    return failure_kind in PROVIDER_THROTTLE_EXEMPT_KINDS


def _parse(ts: Any) -> datetime | None:
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _refundable_stamp(redispatch_at: Sequence[Any], dispatched_at: Any) -> int | None:
    start = _parse(dispatched_at)
    if start is None:
        return None
    best: tuple[datetime, int] | None = None
    for index, raw in enumerate(redispatch_at):
        stamp = _parse(raw)
        if stamp is None or stamp < start:
            continue
        if best is None or stamp >= best[0]:
            best = (stamp, index)
    return None if best is None else best[1]


def exempt_provider_throttle_rework_death(
    state: dict[str, Any],
    issue_number: int,
    entry: dict[str, Any],
    failure_kind: str | None,
    *,
    dispatched_at: Any,
    pr_number: int | None,
    source: str,
    write_gate: WriteGate,
) -> bool:
    write_gate = require_write_gate(write_gate)
    if not is_provider_throttle_rework_death(failure_kind):
        return False
    raw = entry.get("redispatch_at")
    redispatch_at = list(raw) if isinstance(raw, list) else []
    index = _refundable_stamp(redispatch_at, dispatched_at)
    refunded = redispatch_at.pop(index) if index is not None else None
    if refunded is not None:
        entry["redispatch_at"] = redispatch_at
    if pr_number is not None:
        prs = state.setdefault("prs", {})
        prs[str(pr_number)] = {
            **prs.get(str(pr_number), {}),
            "last_rework_failure_kind": failure_kind,
            "last_rework_was_startup_death": True,
            "last_rework_exemption": PROVIDER_THROTTLE_EXEMPTION,
        }
    state.update(
        write_gate.append_event(  # event-consumer: audit-only -- observability for the #2282 exemption; the refund and PR flag above are the enforcement, pinned by tests/test_rework_throttle_exemption.py.
            state,
            "rework_attempt_exempted_provider_throttle",
            {
                "issue_number": issue_number,
                "pr_number": pr_number,
                "failure_kind": failure_kind,
                "source": source,
                "refunded_redispatch_at": refunded,
                "redispatch_count": len(redispatch_at),
            },
        )
    )
    return True
