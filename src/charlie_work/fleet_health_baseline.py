from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

from . import layout
from .atomic_write import write_json_atomic
from .fleet_paths import warn_fleet_dir_virtualization_on_write
from .notify import AttentionEntry
from .state import state_lock, utc_now

logger = logging.getLogger(__name__)


def _fleet_health_state_path(fleet_dir_override: str | None) -> Path:
    return layout.notify_health_state_path(override=fleet_dir_override)


def _load_fleet_health_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, LookupError, ValueError, OSError):
        logger.warning("Fleet health state %s unreadable; starting fresh", path)
        return {}
    issues = data.get("issues") if isinstance(data, dict) else None
    if not isinstance(issues, dict):
        return {}
    return {str(k): str(v) for k, v in issues.items() if isinstance(v, str)}


def _save_fleet_health_state(path: Path, issues: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    warn_fleet_dir_virtualization_on_write(path.parent, context="writing notify_health_state.json")
    payload = {"version": 1, "generated_at": utc_now(), "issues": issues}
    write_json_atomic(path, payload)


def reconcile_fleet_health_baselines(
    baselines: dict[str, str],
    *,
    touched_keys: set[str] | frozenset[str],
    observed_repo_keys: frozenset[str] | None = None,
    registered_repo_keys: frozenset[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    new_baselines = dict(baselines)
    dropped_keys: list[str] = []
    if not observed_repo_keys and not registered_repo_keys:
        return new_baselines, dropped_keys
    for key in list(new_baselines):
        if key in touched_keys:
            continue
        adapter_kind = key.split(":", 1)[0]
        if observed_repo_keys and adapter_kind in observed_repo_keys:
            del new_baselines[key]
        elif (
            registered_repo_keys
            and "/" in adapter_kind
            and adapter_kind not in registered_repo_keys
        ):
            dropped_keys.append(key)
            del new_baselines[key]
    return new_baselines, sorted(dropped_keys)


def _filter_fleet_health_transitions(
    entries: list[AttentionEntry],
    state_file: Path,
    *,
    persistent_mask: list[bool] | None = None,
    observed_repo_keys: frozenset[str] | None = None,
    registered_repo_keys: frozenset[str] | None = None,
) -> list[AttentionEntry]:
    emitted: list[AttentionEntry] = []
    touched_keys: set[str] = set()
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with state_lock(state_file):
        baselines = _load_fleet_health_state(state_file)
        for idx, entry in enumerate(entries):
            is_persistent = persistent_mask[idx] if persistent_mask is not None else True
            if not is_persistent:
                emitted.append(entry)
                continue
            key = f"{entry.adapter_kind}:{entry.issue_number}"
            touched_keys.add(key)
            last = baselines.get(key)
            if last == entry.health:
                continue
            emitted.append(replace(entry, previous_health=last))
            baselines[key] = entry.health
        baselines, dropped_unregistered = reconcile_fleet_health_baselines(
            baselines,
            touched_keys=touched_keys,
            observed_repo_keys=observed_repo_keys,
            registered_repo_keys=registered_repo_keys,
        )
        if dropped_unregistered:
            logger.info(
                "fleet health baseline: dropped %d key(s) whose repo is "
                "not in the current fleet registry: %s",
                len(dropped_unregistered),
                ", ".join(dropped_unregistered),
            )
        _save_fleet_health_state(state_file, baselines)
    return emitted
