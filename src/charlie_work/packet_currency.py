from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .iso_timestamp import parse_iso_timestamp
from .no_op_rework_body import _request_changes_body_drifted
from .rework_outcome import applied_body_outdates_packet
from .unescalate_reset_fields import UNESCALATE_VERDICT_VOIDED_AT_KEY


def _unescalate_stale_packet_body(app: Any, state: Any, pr_number: int, pr: dict) -> bool:
    pr_record = state.get("prs", {}).get(str(pr_number)) if isinstance(state, Mapping) else None
    if not isinstance(pr_record, Mapping):
        return False
    voided_at_raw = pr_record.get(UNESCALATE_VERDICT_VOIDED_AT_KEY)
    voided_at = parse_iso_timestamp(voided_at_raw)
    if voided_at is None:
        return False
    packet_built_at = app._read_packet_built_at(pr_number)
    if packet_built_at is not None and packet_built_at > voided_at:
        return False
    if app._packet_body_current(pr_number, pr):
        return False
    app.write_gate.log_event(
        kind="unescalate_packet_body_stale",
        payload={
            "pr_number": pr_number,
            "issue_number": pr_record.get("issue_number"),
            UNESCALATE_VERDICT_VOIDED_AT_KEY: voided_at_raw,
            "packet_built_at": packet_built_at.isoformat()
            if packet_built_at is not None
            else None,
        },
    )
    return True


def packet_body_current_for_skip(
    app: Any, state: Any, pr_number: int, pr: dict, resolved_decision: Any
) -> bool:
    if _request_changes_body_drifted(app._review_decision(pr_number), pr):
        if not app._packet_body_current(pr_number, pr):
            return False
    if _unescalate_stale_packet_body(app, state, pr_number, pr):
        return False
    if not app.config.watchdog.apply_rework_outcome_on_every_route or "body" not in pr:
        return True
    if not (
        resolved_decision.missing
        or resolved_decision.stale
        or resolved_decision.decision == "pending"
    ):
        return True
    return not applied_body_outdates_packet(
        state, pr_number, pr.get("body"), app._read_packet_body(pr_number)
    )
