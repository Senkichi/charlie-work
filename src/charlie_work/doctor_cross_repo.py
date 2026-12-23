from __future__ import annotations

import datetime
from typing import Any

from .instrumentation import query_events
from .paths import RuntimePaths


_CROSS_REPO_ESCALATION_LOOKBACK_HOURS = 24


def _check_cross_repo_escalations(add: Any, paths: RuntimePaths) -> None:
    cutoff = (
        (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=_CROSS_REPO_ESCALATION_LOOKBACK_HOURS)
        )
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    events = query_events(paths.state_file, kind="dispatch_cross_repo_escalated", since=cutoff)
    if not events:
        return

    repo_counts: dict[str, int] = {}
    unattributed: dict[str, int] = {}
    for event in events:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        found_in_repo = payload.get("found_in_repo")
        if isinstance(found_in_repo, str) and found_in_repo:
            repo_counts[found_in_repo] = repo_counts.get(found_in_repo, 0) + 1
        else:
            reason = payload.get("reason")
            prefix = reason.split(":", 1)[0] if isinstance(reason, str) and reason else "unknown"
            unattributed[prefix] = unattributed.get(prefix, 0) + 1

    detail = (
        f"{len(events)} dispatch_cross_repo_escalated event(s) in the last "
        f"{_CROSS_REPO_ESCALATION_LOOKBACK_HOURS}h, most recent at {events[-1].get('ts')}"
    )
    if repo_counts:
        detail += "; pointing at: " + ", ".join(
            f"{repo} ({count})" for repo, count in sorted(repo_counts.items())
        )
    if unattributed:
        detail += "; unattributed: " + ", ".join(
            f"{prefix} ({count})" for prefix, count in sorted(unattributed.items())
        )
    add(
        "cross-repo escalations",
        False,
        detail,
        severity="warning",
    )
