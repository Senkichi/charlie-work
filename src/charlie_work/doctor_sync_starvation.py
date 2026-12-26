from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

from .instrumentation import query_events
from .pending_sync import SELF_DEPLOY_SYNC_STARVED_KIND


_SYNC_STARVATION_LOOKBACK_HOURS = 24


def _check_sync_starvation(add: Any, self_deploy_state_path: Path) -> None:
    cutoff = (
        (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(hours=_SYNC_STARVATION_LOOKBACK_HOURS)
        )
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    events = query_events(self_deploy_state_path, kind=SELF_DEPLOY_SYNC_STARVED_KIND, since=cutoff)
    if not events:
        return
    latest = events[-1]
    payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
    add(
        "dependency sync starvation",
        False,
        f"{len(events)} self_deploy_sync_starved event(s) in the last "
        f"{_SYNC_STARVATION_LOOKBACK_HOURS}h, most recent at {latest.get('ts')}: "
        f"deferred uv sync pending {payload.get('pending_seconds')}s against a "
        f"{payload.get('starvation_seconds')}s bound",
        severity="warning",
    )
