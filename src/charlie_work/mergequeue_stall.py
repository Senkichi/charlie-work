from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any

from .github import label_names
from .host import current as _host_current
from .state import load_state, state_lock

logger = logging.getLogger(__name__)

STALL_AFTER = timedelta(hours=2)


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def stalled_since(
    *,
    mergequeue_label: str | None,
    pr_labels: Collection[str],
    pr_entry: dict[str, Any],
    now: datetime,
) -> datetime | None:
    if not mergequeue_label or mergequeue_label not in pr_labels:
        return None
    if pr_entry.get("status") != "mergequeue":
        return None
    since_raw = pr_entry.get("mergequeue_since")
    since = _parse(since_raw)
    if since is None or now - since <= STALL_AFTER:
        return None
    if pr_entry.get("mergequeue_stalled_since") == since_raw:
        return None
    return since


def alarm_if_stalled(app: Any, pr: dict[str, Any], pr_entry: dict[str, Any]) -> bool:
    label = app.config.auto_merge.mergequeue_label
    now = _host_current().clock.now()
    labels = label_names(pr)
    if (
        app.dry_run
        or stalled_since(mergequeue_label=label, pr_labels=labels, pr_entry=pr_entry, now=now)
        is None
    ):
        return False
    pr_number = int(pr["number"])
    state_file = app.paths.state_file
    with state_lock(state_file):
        state = load_state(state_file)
        entry = state["prs"].get(str(pr_number), {})
        since = stalled_since(mergequeue_label=label, pr_labels=labels, pr_entry=entry, now=now)
        if since is None:
            return False
        state = app.write_gate.record_event(
            state,
            "mergequeue_stalled",  # event-consumer: scripts/heartbeat_event_alarms.py check_mergequeue_stalled
            {
                "pr_number": pr_number,
                "issue_number": entry.get("issue_number"),
                "mergequeue_label": label,
                "queued_since": entry.get("mergequeue_since"),
                "head_sha": entry.get("mergequeue_head_sha"),
                "dwell_hours": round((now - since).total_seconds() / 3600.0, 2),
                "threshold_hours": STALL_AFTER.total_seconds() / 3600.0,
            },
        )
        state["prs"][str(pr_number)] = {
            **state["prs"].get(str(pr_number), {}),
            "mergequeue_stalled_since": entry.get("mergequeue_since"),
        }
        app.write_gate.save_state(state)
    return True


def alarm_best_effort(app: Any, pr: dict[str, Any], pr_entry: dict[str, Any]) -> bool:
    try:
        return alarm_if_stalled(app, pr, pr_entry)
    except Exception as exc:  # noqa: BLE001 - advisory path: nothing may escape
        logger.warning("mergequeue stall alarm failed for PR #%s: %s", pr.get("number"), exc)
        app.write_gate.log_event(
            # event-consumer: audit-only -- advisory alarm failure; the exception is also logged
            kind="mergequeue_stall_alarm_failed",
            payload={"pr_number": pr.get("number"), "error": f"{type(exc).__name__}: {exc}"},
        )
        return False
