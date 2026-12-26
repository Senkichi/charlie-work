from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def _dispatch_cadence(data: dict[str, Any]) -> dict[str, Any]:
    section = data.get("dispatch_cadence")
    if not isinstance(section, dict):
        return {}
    return dict(section)


def record_non_empty_dispatch(
    data: dict[str, Any], at: str, issue_numbers: list[int]
) -> dict[str, Any]:
    section = _dispatch_cadence(data)
    section["last_non_empty_dispatch_at"] = at
    section["last_non_empty_dispatch_issue_numbers"] = sorted(issue_numbers)
    return {**data, "dispatch_cadence": section}


def last_non_empty_dispatch(data: dict[str, Any]) -> dict[str, Any] | None:
    section = _dispatch_cadence(data)
    at = section.get("last_non_empty_dispatch_at")
    if not at:
        return None
    return {
        "ts": at,
        "issue_numbers": list(section.get("last_non_empty_dispatch_issue_numbers", [])),
    }


def dispatch_baseline_needs_backfill(data: dict[str, Any]) -> bool:
    section = _dispatch_cadence(data)
    if section.get("last_non_empty_dispatch_at"):
        return False
    return not section.get("baseline_backfill_attempted", False)


def mark_dispatch_baseline_backfill_attempted(data: dict[str, Any]) -> dict[str, Any]:
    section = _dispatch_cadence(data)
    section["baseline_backfill_attempted"] = True
    return {**data, "dispatch_cadence": section}


def backfill_dispatch_baseline(data: dict[str, Any], state_path: Path) -> dict[str, Any]:
    if not dispatch_baseline_needs_backfill(data):
        return data

    from .instrumentation import query_events

    found: dict[str, Any] | None = None
    for event in reversed(query_events(state_path, kind="dispatch")):
        issue_numbers = event.get("payload", {}).get("issue_numbers") or []
        if issue_numbers:
            found = {"ts": event["ts"], "issue_numbers": list(issue_numbers)}
            break

    new_data = mark_dispatch_baseline_backfill_attempted(data)
    if found is not None:
        new_data = record_non_empty_dispatch(new_data, found["ts"], found["issue_numbers"])
    return new_data


def is_dispatch_stale_alert_due(
    data: dict[str, Any], *, now: datetime, reminder_minutes: int
) -> bool:
    last_at = _dispatch_cadence(data).get("last_stale_alert_at")
    if not last_at or reminder_minutes <= 0:
        return True
    try:
        last_time = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
        return now >= last_time + timedelta(minutes=reminder_minutes)
    except (ValueError, TypeError):
        return True


def arm_dispatch_stale_alert(data: dict[str, Any], at: str) -> dict[str, Any]:
    section = _dispatch_cadence(data)
    section["last_stale_alert_at"] = at
    return {**data, "dispatch_cadence": section}


_DISPATCH_STALE_RESOLVED_REASONS = frozenset(
    {
        "current_pass_dispatched",
        "within_threshold",
        "empty_backlog",
        "all_ready_blocked_by_dependencies",
        "not_default_host",
    }
)


def clear_dispatch_stale_alert(
    data: dict[str, Any], *, reason: str | None = None
) -> dict[str, Any]:
    if reason not in _DISPATCH_STALE_RESOLVED_REASONS:
        return data
    section = _dispatch_cadence(data)
    if section.get("last_stale_alert_at") is None:
        return data
    section["last_stale_alert_at"] = None
    return {**data, "dispatch_cadence": section}


def _past_dated_state_timestamps(entry: dict[str, Any], now: datetime) -> list[datetime]:
    from .ci_findings import _parse_iso_ts

    times: list[datetime] = []
    for key, value in entry.items():
        if not isinstance(value, str):
            continue
        if not (key.endswith("_at") or key.endswith("_since")):
            continue
        ts = _parse_iso_ts(value)
        if ts is not None and ts <= now:
            times.append(ts)
    return times


def _dependency_root_blocker_progress(
    state: dict[str, Any],
    roots: list[Any],
    now: datetime,
) -> list[dict[str, Any]]:
    from .ci_findings import _parse_iso_ts

    issues_state = state.get("issues")
    prs_state = state.get("prs")
    details: list[dict[str, Any]] = []
    for root in roots:
        if not isinstance(root, dict) or not isinstance(root.get("number"), int):
            continue
        number = root["number"]
        candidates: list[datetime] = []
        updated_at = root.get("updated_at")
        if isinstance(updated_at, str):
            ts = _parse_iso_ts(updated_at)
            if ts is not None and ts <= now:
                candidates.append(ts)
        entry = issues_state.get(str(number)) if isinstance(issues_state, dict) else None
        if isinstance(entry, dict):
            candidates.extend(_past_dated_state_timestamps(entry, now))
        blocking_prs: list[dict[str, Any]] = []
        if isinstance(prs_state, dict):
            for key, pr_entry in sorted(
                prs_state.items(),
                key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 0,
            ):
                if not isinstance(pr_entry, dict):
                    continue
                if str(pr_entry.get("issue_number")) != str(number):
                    continue
                pr_times = _past_dated_state_timestamps(pr_entry, now)
                candidates.extend(pr_times)
                pr_last = max(pr_times) if pr_times else None
                pr_number = pr_entry.get("number")
                blocking_prs.append(
                    {
                        "number": (
                            pr_number
                            if isinstance(pr_number, int)
                            else int(key)
                            if str(key).isdigit()
                            else None
                        ),
                        "status": pr_entry.get("status"),
                        "last_change_at": (
                            pr_last.isoformat().replace("+00:00", "Z") if pr_last else None
                        ),
                    }
                )
        last_change = max(candidates) if candidates else None
        details.append(
            {
                "issue": number,
                "last_change_at": (
                    last_change.isoformat().replace("+00:00", "Z") if last_change else None
                ),
                "idle_seconds": (
                    int((now - last_change).total_seconds()) if last_change else None
                ),
                "blocking_prs": blocking_prs,
            }
        )
    return details
