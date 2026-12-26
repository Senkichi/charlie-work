from __future__ import annotations

import datetime
import logging
from pathlib import Path

from .fleet_registry import _load_registry
from .state import save_state, state_lock

logger = logging.getLogger(__name__)


def _touch_registry_last_seen(
    fleet_json_path: Path,
    touched_keys: list[str],
    now: datetime.datetime,
    retired_by_key: dict[str, bool] | None = None,
) -> None:
    if not touched_keys:
        return
    stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    try:
        with state_lock(fleet_json_path):
            data = _load_registry(fleet_json_path)
            repos = data.get("repos", {})
            changed = False
            for key in touched_keys:
                entry = repos.get(key)
                if entry is None:
                    continue
                entry["last_seen"] = stamp
                if retired_by_key is not None and key in retired_by_key:
                    entry["retired"] = bool(retired_by_key[key])
                changed = True
            if changed:
                data["repos"] = repos
                # write-gate-exempt(issue=1832): standalone bookkeeping predates the WriteGate wave
                save_state(fleet_json_path, data)
    except Exception:
        logger.exception("Failed to bump fleet registry last_seen for touched repos")


def _parse_registry_timestamp(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        normalized = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        return None


def _prune_stale_registry_entries(
    fleet_json_path: Path,
    stale_keys: list[str],
    grace_days: int,
    now: datetime.datetime,
) -> list[str]:
    if not stale_keys or grace_days <= 0:
        return []

    cutoff = now - datetime.timedelta(days=grace_days)
    pruned: list[str] = []

    try:
        with state_lock(fleet_json_path):
            data = _load_registry(fleet_json_path)
            repos = data.get("repos", {})
            for key in stale_keys:
                entry = repos.get(key)
                if entry is None:
                    continue
                last_seen = _parse_registry_timestamp(entry.get("last_seen"))
                if last_seen is None or last_seen > cutoff:
                    continue
                del repos[key]
                pruned.append(key)
            if pruned:
                data["repos"] = repos
                # write-gate-exempt(issue=1372): standalone bookkeeping predates the WriteGate wave
                save_state(fleet_json_path, data)
    except Exception:
        logger.exception("Failed to prune stale fleet registry entries")
        return []

    return pruned
