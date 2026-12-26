from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.state import load_state_locked

REFUSED_ESCALATION_REASON = "infra_rerun_refused"

_PERMANENT_REFUSAL_PHRASES: tuple[str, ...] = ("created over a month ago",)


def is_rerun_already_running(error: str) -> bool:
    return "already running" in error.lower()


def is_permanent_rerun_refusal(error: str) -> bool:
    lowered = error.lower()
    return any(phrase in lowered for phrase in _PERMANENT_REFUSAL_PHRASES)


def _pr_record(state_file: Path, pr_number: int) -> dict[str, Any]:
    record = load_state_locked(state_file).get("prs", {}).get(str(pr_number), {})
    return record if isinstance(record, dict) else {}


def load_refused_run_ids(state_file: Path, pr_number: int, head_key: str) -> set[int]:
    raw = _pr_record(state_file, pr_number).get("infra_rerun_refused") or {}
    ids: set[int] = set()
    if isinstance(raw, dict):
        for raw_id in raw.get(head_key) or []:
            try:
                ids.add(int(raw_id))
            except (TypeError, ValueError):
                continue
    return ids


def refusal_is_sole_remaining_work(
    state_file: Path,
    pr_number: int,
    *,
    dispatched: bool,
    deferred: bool,
    errors: list[str],
) -> bool:
    if dispatched or deferred or not all(is_permanent_rerun_refusal(e) for e in errors):
        return False
    return REFUSED_ESCALATION_REASON not in (
        _pr_record(state_file, pr_number).get("escalation_reasons_seen") or []
    )


def refused_state_patch(head_key: str, refused: set[int]) -> dict[str, Any]:
    return {"infra_rerun_refused": {head_key: sorted(refused)}} if refused else {}
