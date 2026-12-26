from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .atomic_write import write_json_atomic
from .fleet_paths import fleet_dir, warn_fleet_dir_virtualization_on_write
from .instrumentation import log_event, query_events
from .supervise_loop import EXIT_FLEET_PAUSED
from .wedge_watchdog import WEDGE_KILL_EVENT_KIND

logger = logging.getLogger(__name__)

HEARTBEAT_FILENAME = "supervisor-heartbeat.json"

SUPERVISOR_STARTED = "supervisor_started"
SUPERVISOR_EXITED = "supervisor_exited"
FLEET_PASS_COMPLETED = "fleet_pass_completed"
SUPERVISOR_WEDGE_LOOP = "supervisor_wedge_loop"

_FLEET_REPO = "fleet"


def supervisor_heartbeat_path(fleet_dir_override: str | None = None) -> Path:
    return fleet_dir(override=fleet_dir_override) / HEARTBEAT_FILENAME


def _read_heartbeat(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _read_heartbeat_for_merge(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(
            "Supervisor heartbeat at %s is unreadable (%s): %s",
            path,
            type(exc).__name__,
            exc,
        )
        return None
    if not isinstance(data, dict):
        logger.warning(
            "Supervisor heartbeat at %s parsed as %s, not a JSON object",
            path,
            type(data).__name__,
        )
        return None
    return data


def _write_heartbeat(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    warn_fleet_dir_virtualization_on_write(
        path.parent, context="writing supervisor-heartbeat.json"
    )
    write_json_atomic(path, payload)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _seconds_between(start_iso: str | None, end_iso: str | None) -> float | None:
    start = _parse_iso(start_iso)
    end = _parse_iso(end_iso)
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def write_supervisor_heartbeat(path: Path, payload: dict[str, Any]) -> None:
    _write_heartbeat(path, payload)


def read_supervisor_heartbeat(fleet_dir_override: str | None = None) -> dict[str, Any] | None:
    return _read_heartbeat(supervisor_heartbeat_path(fleet_dir_override))


def record_supervisor_started(
    fleet_dir_override: str | None,
    *,
    pid: int,
    started_at: str,
    full_pass_interval_seconds: int,
    max_pass_runtime_seconds: int | None = None,
    wedge_kill_loop_alarm: int | None = None,
    orchestrator_root: str | None = None,
) -> None:
    if max_pass_runtime_seconds is None:
        max_pass_runtime_seconds = full_pass_interval_seconds
    path = supervisor_heartbeat_path(fleet_dir_override)
    heartbeat = {
        "pid": pid,
        "started_at": started_at,
        "last_beat_at": started_at,
        "pass_number": 0,
        "full_pass_interval_seconds": full_pass_interval_seconds,
        "max_pass_runtime_seconds": max_pass_runtime_seconds,
        "wedge_kill_loop_alarm": wedge_kill_loop_alarm,
        "orchestrator_root": orchestrator_root,
        "exited_at": None,
        "exit_code": None,
    }
    try:
        _write_heartbeat(path, heartbeat)
    except OSError as exc:
        logger.warning("Failed to write supervisor heartbeat at %s: %s", path, exc)
    try:
        log_event(
            path,
            # event-consumer: audit-only -- companion audit record to the heartbeat file
            SUPERVISOR_STARTED,
            {
                "pid": pid,
                "started_at": started_at,
                "full_pass_interval_seconds": full_pass_interval_seconds,
                "max_pass_runtime_seconds": max_pass_runtime_seconds,
                "wedge_kill_loop_alarm": wedge_kill_loop_alarm,
                "orchestrator_root": orchestrator_root,
            },
            repo=_FLEET_REPO,
        )
    except OSError as exc:
        logger.warning("Failed to log supervisor_started event for %s: %s", path, exc)


def update_supervisor_heartbeat(
    fleet_dir_override: str | None,
    *,
    pass_number: int,
    last_beat_at: str,
    orchestrator_root: str | None = None,
) -> None:
    path = supervisor_heartbeat_path(fleet_dir_override)
    existing = _read_heartbeat_for_merge(path)
    if existing is None:
        logger.warning(
            "Supervisor heartbeat at %s exists but is unreadable; skipping "
            "refresh to avoid overwriting it with an incomplete record",
            path,
        )
        return
    existing.update(
        {
            "last_beat_at": last_beat_at,
            "pass_number": pass_number,
        }
    )
    if orchestrator_root is not None:
        existing["orchestrator_root"] = orchestrator_root
    try:
        _write_heartbeat(path, existing)
    except OSError as exc:
        logger.warning("Failed to refresh supervisor heartbeat at %s: %s", path, exc)


def detect_prior_abnormal_exit(
    fleet_dir_override: str | None,
) -> dict[str, Any] | None:
    data = _read_heartbeat(supervisor_heartbeat_path(fleet_dir_override))
    if data is None:
        return None
    if data.get("exited_at"):
        return None
    if not data.get("last_beat_at"):
        return None
    return {
        "prior_pid": data.get("pid"),
        "prior_started_at": data.get("started_at"),
        "prior_last_beat_at": data.get("last_beat_at"),
        "prior_pass_number": data.get("pass_number"),
        "uptime_seconds": _seconds_between(data.get("started_at"), data.get("last_beat_at")),
    }


def record_prior_abnormal_exit(
    fleet_dir_override: str | None,
    prior: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "exit_code": None,
        "uptime_seconds": prior.get("uptime_seconds"),
        "passes": prior.get("prior_pass_number"),
        "reason": "prior_supervisor_terminated_without_exit_event",
        "prior_pid": prior.get("prior_pid"),
        "prior_started_at": prior.get("prior_started_at"),
        "prior_last_beat_at": prior.get("prior_last_beat_at"),
    }
    log_event(
        supervisor_heartbeat_path(fleet_dir_override),
        SUPERVISOR_EXITED,
        payload,
        repo=_FLEET_REPO,
    )
    return payload


def record_supervisor_exit(
    fleet_dir_override: str | None,
    *,
    exit_code: int,
    passes: int,
    started_at: str,
    reason: str,
) -> dict[str, Any]:
    path = supervisor_heartbeat_path(fleet_dir_override)
    exited_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = {
        "exit_code": exit_code,
        "uptime_seconds": _seconds_between(started_at, exited_at),
        "passes": passes,
        "reason": reason,
    }
    log_event(
        path, SUPERVISOR_EXITED, payload, repo=_FLEET_REPO
    )  # event-consumer: audit-only -- companion audit record to the heartbeat's own
    existing = _read_heartbeat_for_merge(path)
    if existing is None:
        logger.warning(
            "Supervisor heartbeat at %s exists but is unreadable; skipping "
            "exit stamp to avoid overwriting it with an incomplete record",
            path,
        )
        return payload
    existing.update({"exited_at": exited_at, "exit_code": exit_code})
    try:
        _write_heartbeat(path, existing)
    except OSError as exc:
        logger.warning("Failed to stamp supervisor exit in heartbeat at %s: %s", path, exc)
    return payload


def is_exit_alertable(exit_code: int | None) -> bool:
    return exit_code not in (0, EXIT_FLEET_PAUSED)


def record_fleet_pass_completed(
    fleet_dir_override: str | None,
    *,
    pass_number: int,
    outcome: str,
) -> None:
    path = supervisor_heartbeat_path(fleet_dir_override)
    try:
        # write-gate-exempt(issue=1832): standalone bookkeeping predates the WriteGate wave
        log_event(
            path,
            FLEET_PASS_COMPLETED,
            {"pass_number": pass_number, "outcome": outcome},
            repo=_FLEET_REPO,
        )
    except OSError as exc:
        logger.warning("Failed to log fleet_pass_completed event for %s: %s", path, exc)


_WEDGE_LOOP_DETECTION_LOOKBACK = 500


def detect_wedge_kill_loop(
    fleet_dir_override: str | None,
    *,
    threshold: int,
    lookback: int = _WEDGE_LOOP_DETECTION_LOOKBACK,
) -> dict[str, Any] | None:
    if threshold <= 0:
        return None
    path = supervisor_heartbeat_path(fleet_dir_override)
    recent = query_events(path, limit=lookback)
    count = 0
    since: str | None = None
    first_kill_at: str | None = None
    last_kill_at: str | None = None
    for event in reversed(recent):
        kind = event.get("kind")
        if kind == FLEET_PASS_COMPLETED:
            since = event.get("ts")
            break
        if kind == WEDGE_KILL_EVENT_KIND:
            count += 1
            if last_kill_at is None:
                last_kill_at = event.get("ts")
            first_kill_at = event.get("ts")
    if count != threshold:
        return None
    return {
        "count": count,
        "threshold": threshold,
        "since_pass_completed_at": since,
        "first_kill_at": first_kill_at,
        "last_kill_at": last_kill_at,
    }


def record_wedge_kill_loop(
    fleet_dir_override: str | None,
    detection: dict[str, Any],
) -> dict[str, Any]:
    payload = dict(detection)
    # write-gate-exempt(issue=1832): standalone bookkeeping predates the WriteGate wave
    log_event(
        supervisor_heartbeat_path(fleet_dir_override),
        SUPERVISOR_WEDGE_LOOP,
        payload,
        repo=_FLEET_REPO,
    )
    return payload
