from __future__ import annotations

from datetime import datetime
from typing import Any

LOCAL_PARK_DEFER_MAX_PASSES = 3

LOCAL_PARK_DEFER_FIELDS = (
    "local_park_defer_count",
    "local_park_defer_since",
    "local_park_defer_pass_key",
    "local_park_defer_reason",
)


def dead_dispatched_reap_due(
    *,
    state: dict[str, Any],
    entry: dict[str, Any],
    dead_dispatched_reap_minutes: float,
    now: datetime,
) -> bool:
    import charlie_work.worker_fate as _fate
    import charlie_work.workflow as _wf

    orphan_drift_at = entry.get("orphan_drift_at")
    drift_dt = _wf._parse_iso_timestamp(orphan_drift_at) if orphan_drift_at else None
    if drift_dt is None or dead_dispatched_reap_minutes <= 0:
        return False
    grace_anchor = drift_dt
    if _fate.persisted_failure(entry).is_throttle:
        throttled_until_dt = _wf._parse_iso_timestamp(state.get("throttled_until"))
        if throttled_until_dt is not None:
            if throttled_until_dt > now:
                return False
            grace_anchor = max(drift_dt, throttled_until_dt)
    return (now - grace_anchor).total_seconds() / 60 >= dead_dispatched_reap_minutes


def note_local_park_deferral(entry: dict[str, Any], *, now: datetime, reason: str) -> int:
    pass_key = now.isoformat()
    if entry.get("local_park_defer_pass_key") == pass_key:
        return int(entry.get("local_park_defer_count") or 0)
    count = int(entry.get("local_park_defer_count") or 0) + 1
    entry["local_park_defer_count"] = count
    entry["local_park_defer_pass_key"] = pass_key
    entry["local_park_defer_reason"] = reason
    if count == 1:
        entry["local_park_defer_since"] = pass_key.replace("+00:00", "Z")
    return count


def defer_or_expire_local_park(
    entry: dict[str, Any],
    *,
    issue_number: int,
    reason: str,
    now: datetime,
    orphan_drift_at: Any,
    sweep_events: list[tuple[str, dict[str, Any]]],
) -> bool:
    defer_count = note_local_park_deferral(entry, now=now, reason=reason)
    if defer_count >= LOCAL_PARK_DEFER_MAX_PASSES:
        return False
    fingerprint = f"local_park_reap_deferred:{reason}"
    if entry.get("orphan_drift_fingerprint") != fingerprint:
        entry["orphan_drift_fingerprint"] = fingerprint
        sweep_events.append(
            (
                "orphaned_worker_drift",
                {
                    "issue_number": issue_number,
                    "previous_status": "dispatched",
                    "reason": "dead_dispatched_local_park_deferred",
                    "detail": reason,
                    "orphan_drift_at": orphan_drift_at,
                    "defer_count": defer_count,
                    "defer_max": LOCAL_PARK_DEFER_MAX_PASSES,
                },
            )
        )
    return True


def clear_local_park_deferral(entry: dict[str, Any]) -> None:
    for field_name in LOCAL_PARK_DEFER_FIELDS:
        entry.pop(field_name, None)
