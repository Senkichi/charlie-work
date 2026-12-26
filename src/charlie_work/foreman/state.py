from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..atomic_write import write_json_atomic
from . import FOREMAN_STATES, Result
from .paths import state_path

DEFAULT_STATE = "paused"


@dataclass(frozen=True)
class AuthoredIssue:
    number: int
    body_hash: str


@dataclass(frozen=True)
class ForemanState:
    state: str = DEFAULT_STATE
    event_cursor: int = 0
    inbox_cursor: int = 0
    signal_cursor: int = 0
    lifecycle_fingerprint: str = ""
    turns_total: int = 0
    turns_today: int = 0
    turns_today_date: str = ""
    consecutive_failures: int = 0
    last_turn_at: str | None = None
    last_scheduled_turn_at: str | None = None
    last_turn_id: str | None = None
    issues: dict[int, AuthoredIssue] = field(default_factory=dict)
    degraded_reasons: tuple[str, ...] = ()
    breaker_item_id: str | None = None
    breaker_ack_sample: tuple[int, ...] = ()
    forced_arming: str | None = None
    verdict_raised: bool = False
    verdict_item_id: str | None = None
    version: int = 1


def _to_payload(state: ForemanState) -> dict[str, Any]:
    return {
        "version": state.version,
        "state": state.state,
        "event_cursor": state.event_cursor,
        "inbox_cursor": state.inbox_cursor,
        "signal_cursor": state.signal_cursor,
        "lifecycle_fingerprint": state.lifecycle_fingerprint,
        "turns_total": state.turns_total,
        "turns_today": state.turns_today,
        "turns_today_date": state.turns_today_date,
        "consecutive_failures": state.consecutive_failures,
        "last_turn_at": state.last_turn_at,
        "last_scheduled_turn_at": state.last_scheduled_turn_at,
        "last_turn_id": state.last_turn_id,
        "issues": {
            str(number): {"body_hash": issue.body_hash}
            for number, issue in sorted(state.issues.items())
        },
        "degraded_reasons": list(state.degraded_reasons),
        "breaker_item_id": state.breaker_item_id,
        "breaker_ack_sample": list(state.breaker_ack_sample),
        "forced_arming": state.forced_arming,
        "verdict_raised": state.verdict_raised,
        "verdict_item_id": state.verdict_item_id,
    }


def _str_tuple(raw: Any) -> tuple[str, ...]:
    return tuple(v for v in raw if isinstance(v, str)) if isinstance(raw, list) else ()


def _int_tuple(raw: Any) -> tuple[int, ...]:
    return tuple(v for v in raw if isinstance(v, int)) if isinstance(raw, list) else ()


def _issue_from(number: int, raw: Any) -> AuthoredIssue | None:
    if isinstance(raw, dict):
        body_hash = raw.get("body_hash", "")
    elif isinstance(raw, str):
        body_hash = raw
    else:
        return None
    if not isinstance(body_hash, str):
        return None
    return AuthoredIssue(number=number, body_hash=body_hash)


def _from_payload(raw: Any) -> ForemanState:
    if not isinstance(raw, dict):
        return ForemanState()
    state_value = raw.get("state")
    issues: dict[int, AuthoredIssue] = {}
    raw_issues = raw.get("issues")
    if isinstance(raw_issues, dict):
        for key, entry in raw_issues.items():
            try:
                number = int(key)
            except (TypeError, ValueError):
                continue
            decoded = _issue_from(number, entry)
            if decoded is not None:
                issues[number] = decoded
    return ForemanState(
        state=state_value if state_value in FOREMAN_STATES else DEFAULT_STATE,
        event_cursor=raw.get("event_cursor") if isinstance(raw.get("event_cursor"), int) else 0,
        inbox_cursor=raw.get("inbox_cursor") if isinstance(raw.get("inbox_cursor"), int) else 0,
        signal_cursor=(
            raw.get("signal_cursor") if isinstance(raw.get("signal_cursor"), int) else 0
        ),
        lifecycle_fingerprint=(
            raw.get("lifecycle_fingerprint")
            if isinstance(raw.get("lifecycle_fingerprint"), str)
            else ""
        ),
        turns_total=raw.get("turns_total") if isinstance(raw.get("turns_total"), int) else 0,
        turns_today=raw.get("turns_today") if isinstance(raw.get("turns_today"), int) else 0,
        turns_today_date=(
            raw.get("turns_today_date") if isinstance(raw.get("turns_today_date"), str) else ""
        ),
        consecutive_failures=(
            raw.get("consecutive_failures")
            if isinstance(raw.get("consecutive_failures"), int)
            else 0
        ),
        last_turn_at=raw.get("last_turn_at") if isinstance(raw.get("last_turn_at"), str) else None,
        last_scheduled_turn_at=(
            raw.get("last_scheduled_turn_at")
            if isinstance(raw.get("last_scheduled_turn_at"), str)
            else None
        ),
        last_turn_id=(
            raw.get("last_turn_id") if isinstance(raw.get("last_turn_id"), str) else None
        ),
        issues=issues,
        degraded_reasons=_str_tuple(raw.get("degraded_reasons")),
        breaker_item_id=(
            raw.get("breaker_item_id") if isinstance(raw.get("breaker_item_id"), str) else None
        ),
        breaker_ack_sample=_int_tuple(raw.get("breaker_ack_sample")),
        forced_arming=(
            raw.get("forced_arming") if raw.get("forced_arming") in ("propose",) else None
        ),
        verdict_raised=raw.get("verdict_raised") is True,
        verdict_item_id=(
            raw.get("verdict_item_id") if isinstance(raw.get("verdict_item_id"), str) else None
        ),
        version=raw.get("version") if isinstance(raw.get("version"), int) else 1,
    )


def read_state_snapshot(foreman_root: Path) -> ForemanState:
    try:
        path = state_path(foreman_root)
    except ValueError:
        return ForemanState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ForemanState()
    return _from_payload(raw)


def save_state(foreman_root: Path, state: ForemanState) -> Result[ForemanState]:
    if state.state not in FOREMAN_STATES:
        return Result(
            error=f"foreman state {state.state!r}: must be one of {sorted(FOREMAN_STATES)}"
        )
    try:
        path = state_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    if not path.parent.is_dir():
        return Result(error=f"{path.name}: parent directory {path.parent} does not exist")
    try:
        write_json_atomic(path, _to_payload(state))
    except OSError as exc:
        return Result(error=f"state.json: unwritable: {exc}")
    return Result(value=state)


def with_updates(current: ForemanState, **changes: Any) -> ForemanState:
    return replace(current, **changes)
