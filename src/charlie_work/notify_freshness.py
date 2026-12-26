from __future__ import annotations

import dataclasses
import logging
import time
from pathlib import Path
from typing import Any

from . import layout
from .instrumentation import log_event
from .notify import digest_file_status
from .notify_digest_check import NOTIFY_DIGEST_STALE_HOURS

logger = logging.getLogger(__name__)

NOTIFY_DIGEST_STALE_SECONDS = NOTIFY_DIGEST_STALE_HOURS * 60 * 60

_stale_episodes: dict[str, float] = {}


def _resolve_for_event(file_path: str) -> str | None:
    if not file_path:
        return None
    try:
        return str(Path(file_path).resolve())
    except (OSError, RuntimeError, ValueError):
        try:
            return str(Path(file_path).absolute())
        except (OSError, RuntimeError, ValueError):
            return file_path


def resolve_fleet_notify(notify_config: Any, state_root: Path) -> Any:
    if notify_config is None or not dataclasses.is_dataclass(notify_config):
        return notify_config
    if getattr(notify_config, "file_path", ""):
        return notify_config
    return dataclasses.replace(
        notify_config, file_path=str(layout.notify_digest_default(state_root))
    )


def check_notify_digest_freshness(
    notify_config: Any, fleet_state_path: Path, *, now: float | None = None
) -> None:
    try:
        status = digest_file_status(notify_config, now=now)
    except Exception:
        return
    if status is None:
        return
    now_ts = time.time() if now is None else now
    file_key = str(getattr(notify_config, "file_path", "") or "")
    stale = not status.exists or (
        status.age_seconds is not None and status.age_seconds > NOTIFY_DIGEST_STALE_SECONDS
    )
    if not stale:
        _stale_episodes.pop(file_key, None)
        return
    last_reported = _stale_episodes.get(file_key)
    if last_reported is not None and (now_ts - last_reported) < NOTIFY_DIGEST_STALE_SECONDS:
        return
    _stale_episodes[file_key] = now_ts
    try:
        # write-gate-exempt(issue=1859): fleet-level supervisor telemetry; no repo WriteGate in scope
        log_event(
            fleet_state_path,
            "notify_digest_stale",
            {
                "file_path": file_key,
                "resolved_file_path": _resolve_for_event(file_key),
                "exists": status.exists,
                "age_seconds": (None if status.age_seconds is None else round(status.age_seconds)),
                "stale_after_seconds": NOTIFY_DIGEST_STALE_SECONDS,
            },
        )
    except Exception:
        logger.debug("Failed to record notify_digest_stale", exc_info=True)


def report_notify_resolution(
    notify_config: Any, global_config_path: Path, fleet_state_path: Path
) -> None:
    if notify_config is None:
        enabled, sink, file_path = False, "", ""
    else:
        enabled = bool(getattr(notify_config, "enabled", False))
        sink = str(getattr(notify_config, "sink", "") or "").lower()
        file_path = str(getattr(notify_config, "file_path", "") or "")
    resolved = _resolve_for_event(file_path) if sink == "file" else None
    misconfigured = enabled and sink == "file" and not file_path

    if notify_config is None:
        logger.info("Fleet supervisor notify config: no notify section (disabled)")
    else:
        logger.info(
            "Fleet supervisor notify config: enabled=%s sink=%s file_path=%s",
            enabled,
            sink or "(unset)",
            file_path or "(unset)",
        )
    if misconfigured:
        logger.warning(
            "Fleet supervisor notify config: enabled with sink=file but "
            "file_path is unset -- every emit_digest call will fail "
            "'file_path is empty'; set notify.file_path in the config "
            "layer that supplies it (see %s or the checkout's "
            "orchestrator.config.yaml)",
            global_config_path,
        )

    try:
        # write-gate-exempt(issue=1859): fleet-level supervisor telemetry; no repo WriteGate in scope
        log_event(
            fleet_state_path,
            "notify_resolution",
            {
                "enabled": enabled,
                "sink": sink,
                "file_path": file_path,
                "resolved_file_path": resolved,
                "file_path_empty": misconfigured,
                "global_config_path": str(global_config_path),
            },
            level="warning" if misconfigured else "info",
        )
    except Exception:
        logger.debug("Failed to record notify_resolution", exc_info=True)
