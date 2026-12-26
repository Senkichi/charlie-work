from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from subprocess import Popen
from typing import Any

from .instrumentation import log_event

logger = logging.getLogger(__name__)

WEDGE_KILL_EVENT_KIND = "supervisor_wedged_killed"

WEDGE_KILL_STALE_MULTIPLIER = 3

WEDGE_KILL_DEFAULT_PASS_TIMEOUT_SECONDS = 1800

WEDGE_KILL_POLL_INTERVAL_SECONDS = 60.0

WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS = 300.0

WEDGE_REASON_NO_HEARTBEAT = "no_heartbeat_after_grace"
WEDGE_REASON_NO_FRESH_BEAT = "no_fresh_beat_after_grace"
WEDGE_REASON_BEAT_STALE = "beat_stale_beyond_threshold"


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class WedgeWatchdog:
    def __init__(
        self,
        process: Popen[Any],
        heartbeat_path: Path,
        *,
        stale_multiplier: int = WEDGE_KILL_STALE_MULTIPLIER,
        default_pass_timeout_seconds: int = WEDGE_KILL_DEFAULT_PASS_TIMEOUT_SECONDS,
        poll_interval_seconds: float = WEDGE_KILL_POLL_INTERVAL_SECONDS,
        first_beat_grace_seconds: float = WEDGE_KILL_FIRST_BEAT_GRACE_SECONDS,
        clock: Callable[[], datetime] | None = None,
        log: Callable[[str], None] | None = None,
        sleep_func: Callable[[float], None] | None = None,
        log_event_fn: Callable[..., None] | None = None,
    ) -> None:
        self._process = process
        self._heartbeat_path = heartbeat_path
        self._stale_multiplier = stale_multiplier
        self._default_pass_timeout_seconds = default_pass_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._first_beat_grace_seconds = first_beat_grace_seconds
        self._clock = clock if clock is not None else lambda: datetime.now(UTC)
        self._log = log if log is not None else lambda msg: print(msg, flush=True)
        self._sleep = sleep_func if sleep_func is not None else time.sleep
        self._log_event_fn = log_event_fn if log_event_fn is not None else log_event
        self._killed = False
        self._child_started_at = self._clock()

    @property
    def killed(self) -> bool:
        return self._killed

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._run, name="wedge-watchdog", daemon=True)
        thread.start()
        return thread

    def _derive_pass_timeout(self, heartbeat: dict[str, Any]) -> int:
        for key in ("max_pass_runtime_seconds", "full_pass_interval_seconds"):
            raw = heartbeat.get(key)
            try:
                value = int(raw) if raw is not None else None
            except (TypeError, ValueError):
                value = None
            if value is not None and value > 0:
                return value
        return self._default_pass_timeout_seconds

    def _read_heartbeat(self) -> dict[str, Any] | None:
        if not self._heartbeat_path.exists():
            return None
        try:
            data = json.loads(self._heartbeat_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "WedgeWatchdog: heartbeat at %s unreadable (%s); skipping check",
                self._heartbeat_path,
                exc,
            )
            return None
        return data if isinstance(data, dict) else None

    def _elapsed_since_start(self) -> float:
        return (self._clock() - self._child_started_at).total_seconds()

    def _is_wedged(self) -> tuple[bool, dict[str, Any] | None, str | None]:
        heartbeat = self._read_heartbeat()
        if heartbeat is None:
            if self._elapsed_since_start() > self._first_beat_grace_seconds:
                return True, None, WEDGE_REASON_NO_HEARTBEAT
            return False, None, None
        last_beat = _parse_iso(heartbeat.get("last_beat_at"))
        spawn_anchor = self._child_started_at.replace(microsecond=0)
        if last_beat is None or last_beat < spawn_anchor:
            if self._elapsed_since_start() > self._first_beat_grace_seconds:
                return True, heartbeat, WEDGE_REASON_NO_FRESH_BEAT
            return False, heartbeat, None
        if heartbeat.get("exited_at"):
            return False, heartbeat, None
        age_seconds = (self._clock() - last_beat).total_seconds()
        pass_timeout = self._derive_pass_timeout(heartbeat)
        threshold_seconds = self._stale_multiplier * pass_timeout
        if age_seconds > threshold_seconds:
            return True, heartbeat, WEDGE_REASON_BEAT_STALE
        return False, heartbeat, None

    def _run(self) -> None:
        try:
            while True:
                self._sleep(self._poll_interval_seconds)
                if self._process.poll() is not None:
                    return
                wedged, heartbeat, reason = self._is_wedged()
                if not wedged:
                    continue
                if self._kill(heartbeat, reason):
                    return
        except Exception:
            logger.exception("WedgeWatchdog: unexpected error in monitor loop")

    def _kill(self, heartbeat: dict[str, Any] | None, reason: str | None) -> bool:
        hb = heartbeat if heartbeat is not None else {}
        heartbeat_pid = hb.get("pid")
        last_beat = hb.get("last_beat_at")
        pass_timeout = self._derive_pass_timeout(hb)
        threshold_seconds = self._stale_multiplier * pass_timeout
        age_seconds: float | None = None
        last_beat_dt = _parse_iso(last_beat)
        if last_beat_dt is not None:
            age_seconds = (self._clock() - last_beat_dt).total_seconds()
        age_display = f"{age_seconds:.0f}s" if age_seconds is not None else "unknown"
        if reason == WEDGE_REASON_NO_HEARTBEAT:
            evidence = (
                f"no heartbeat file appeared within "
                f"grace={self._first_beat_grace_seconds:.0f}s of launch"
            )
        elif reason == WEDGE_REASON_NO_FRESH_BEAT:
            evidence = (
                f"on-disk heartbeat predates this child (last_beat={last_beat}, "
                f"child spawned {self._child_started_at.isoformat()}); no fresh beat "
                f"within grace={self._first_beat_grace_seconds:.0f}s of launch"
            )
        else:
            evidence = (
                f"heartbeat stale ({last_beat}); age={age_display} exceeds "
                f"threshold={threshold_seconds:.0f}s ({self._stale_multiplier}x "
                f"max_pass_runtime_seconds={pass_timeout}s)"
            )
        message = (
            f"wedge-watchdog: supervisor child pid={self._process.pid} wedged "
            f"[{reason}]: {evidence}. Terminating so the "
            f"scheduled task's next tick relaunches a fresh daemon."
        )
        self._log(message)
        try:
            self._process.kill()
        except Exception:
            logger.exception("WedgeWatchdog: failed to kill process pid=%s", self._process.pid)
            return False
        self._killed = True
        try:
            self._log_event_fn(
                self._heartbeat_path,
                WEDGE_KILL_EVENT_KIND,
                {
                    "pid": self._process.pid,
                    "reason": reason,
                    "heartbeat_pid": heartbeat_pid,
                    "last_beat_at": last_beat,
                    "age_seconds": age_seconds,
                    "threshold_seconds": threshold_seconds,
                    "stale_multiplier": self._stale_multiplier,
                    "pass_timeout_seconds": pass_timeout,
                },
                repo="fleet",
            )
        except Exception:
            logger.exception("WedgeWatchdog: failed to record kill event")
        return True
