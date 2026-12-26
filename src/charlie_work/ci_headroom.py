from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from charlie_work.instrumentation import log_event, query_events

logger = logging.getLogger(__name__)

ALLOCATION_EVENT_KIND = "runner_allocation"

UNAVAILABLE_EVENT_KIND = "ci_headroom_unavailable"

DEFAULT_MAX_DATA_AGE_MINUTES = 30


def ci_headroom_available(
    repo: str,
    *,
    headroom_ratio: float,
    fleet_state_path: Path,
    max_data_age_minutes: int = DEFAULT_MAX_DATA_AGE_MINUTES,
    now: datetime | None = None,
    min_in_flight_demand: int = 0,
    diagnostic_state_path: Path | None = None,
    diagnostic_repo: str | None = None,
) -> int | None:
    resolved_now = now if now is not None else datetime.now(UTC)
    diag_state_path = (
        diagnostic_state_path if diagnostic_state_path is not None else fleet_state_path
    )
    diag_repo = diagnostic_repo if diagnostic_repo is not None else repo

    def log_unavailable(reason: str, detail: str) -> None:
        _log_unavailable(
            diag_state_path,
            diag_repo,
            reason,
            detail,
            now=resolved_now,
            min_interval_minutes=max_data_age_minutes,
        )

    events = query_events(fleet_state_path, kind=ALLOCATION_EVENT_KIND, limit=1)
    if not events:
        log_unavailable("no_data", "no runner_allocation event recorded")
        return None
    event = events[0]

    event_time = _parse_event_ts(event.get("ts"))
    if event_time is None:
        log_unavailable(
            "malformed",
            f"unreadable timestamp on runner_allocation event: {event.get('ts')!r}",
        )
        return None

    age = resolved_now - event_time
    max_age = timedelta(minutes=max_data_age_minutes)
    if age > max_age:
        log_unavailable(
            "stale",
            f"freshest runner_allocation event is {age} old (max {max_age})",
        )
        return None

    payload = event.get("payload")
    if not isinstance(payload, dict):
        log_unavailable("malformed", "runner_allocation event payload is not a dict")
        return None

    target = _target_for_repo(payload, repo)
    if target is None:
        log_unavailable(
            "unconfigured",
            f"{repo} has no entry in the latest runner_allocation plan's targets",
        )
        return None

    if target.get("pinned"):
        log_unavailable(
            "pinned",
            f"{repo}'s demand is pinned (unmeasurable) this pass; its reported "
            "demand is a bookkeeping placeholder, not a real reading",
        )
        return None

    capacity = target.get("capacity")
    demand = target.get("demand")
    if not _is_plain_int(capacity) or not _is_plain_int(demand):
        log_unavailable(
            "malformed",
            f"{repo}'s allocation target has non-integer capacity/demand: {target!r}",
        )
        return None

    effective_demand = max(demand, min_in_flight_demand)
    return max(0, math.floor(capacity * headroom_ratio) - effective_demand)


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _target_for_repo(payload: dict[str, Any], repo: str) -> dict[str, Any] | None:
    targets = payload.get("targets")
    if not isinstance(targets, list):
        return None
    for entry in targets:
        if isinstance(entry, dict) and entry.get("repo") == repo:
            return entry
    return None


def _parse_event_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _log_unavailable(
    state_path: Path,
    repo: str,
    reason: str,
    detail: str,
    *,
    now: datetime,
    min_interval_minutes: int,
) -> None:
    if not _unavailable_should_emit(
        state_path, repo, reason, now=now, min_interval_minutes=min_interval_minutes
    ):
        return
    logger.info("ci_headroom_available(%s): unavailable (%s): %s", repo, reason, detail)
    log_event(
        state_path,
        UNAVAILABLE_EVENT_KIND,
        {"reason": reason, "detail": detail},
        repo=repo,
        level="warning",
    )


def _unavailable_should_emit(
    state_path: Path,
    repo: str,
    reason: str,
    *,
    now: datetime,
    min_interval_minutes: int,
) -> bool:
    previous = query_events(state_path, kind=UNAVAILABLE_EVENT_KIND, repo=repo, limit=1)
    if not previous:
        return True
    prior_payload = previous[0].get("payload")
    prior_reason = prior_payload.get("reason") if isinstance(prior_payload, dict) else None
    if prior_reason != reason:
        return True
    prior_time = _parse_event_ts(previous[0].get("ts"))
    if prior_time is None:
        return True
    return now - prior_time >= timedelta(minutes=min_interval_minutes)
