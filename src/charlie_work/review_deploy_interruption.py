from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from charlie_work.instrumentation import query_events

SELF_DEPLOY_SUCCEEDED = "self_deploy_succeeded"


def self_deploy_state_path() -> Path:
    from charlie_work.supervise import _self_deploy_state_path, orchestrator_root

    return _self_deploy_state_path(orchestrator_root())


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def deploy_interrupted_review(
    started_at: str | None, deploy_state_path: Path | None
) -> str | None:
    started = _parse_ts(started_at)
    if started is None or deploy_state_path is None:
        return None
    if not deploy_state_path.with_name("events.db").exists():
        return None
    try:
        events = query_events(deploy_state_path, kind=SELF_DEPLOY_SUCCEEDED, limit=20)
    except Exception:
        return None
    for event in reversed(events):
        if not (event.get("payload") or {}).get("changed"):
            continue
        ts = event.get("ts")
        deployed = _parse_ts(ts)
        if deployed is not None and deployed > started:
            return ts
    return None
