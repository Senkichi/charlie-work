from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from charlie_work.heartbeat_alarms_fleet import (
    SUPERVISOR_HEARTBEAT_DEFAULT_PASS_TIMEOUT_SECONDS,
    SUPERVISOR_HEARTBEAT_STALE_MULTIPLIER,
)

DEFAULT_PASS_INTERVAL_SECONDS = 300.0
MIN_GAP_SAMPLES = 10
P90_MULTIPLIER = 2.0
INTERVAL_MULTIPLIER = 3.0


def _positive(value: Any) -> float | None:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
    return float(value) if ok else None


def pass_interval_seconds(heartbeat: Mapping[str, Any] | None) -> float:
    value = _positive((heartbeat or {}).get("full_pass_interval_seconds"))
    return value if value is not None else DEFAULT_PASS_INTERVAL_SECONDS


def max_pass_runtime_seconds(heartbeat: Mapping[str, Any] | None) -> float:
    value = _positive((heartbeat or {}).get("max_pass_runtime_seconds"))
    return value if value is not None else float(SUPERVISOR_HEARTBEAT_DEFAULT_PASS_TIMEOUT_SECONDS)


def supervisor_beat_threshold_seconds(heartbeat: Mapping[str, Any] | None) -> float:
    base = _positive((heartbeat or {}).get("max_pass_runtime_seconds"))
    if base is None:
        base = _positive((heartbeat or {}).get("full_pass_interval_seconds"))
    if base is None:
        base = float(SUPERVISOR_HEARTBEAT_DEFAULT_PASS_TIMEOUT_SECONDS)
    return SUPERVISOR_HEARTBEAT_STALE_MULTIPLIER * base


def stale_threshold_seconds(
    heartbeat: Mapping[str, Any] | None,
    collector_interval: float,
    observed_gap_p90: float | None = None,
) -> float:
    interval = pass_interval_seconds(heartbeat)
    floor = INTERVAL_MULTIPLIER * interval + collector_interval
    if observed_gap_p90 is not None and observed_gap_p90 > 0:
        return max(floor, P90_MULTIPLIER * observed_gap_p90)
    return max(floor, interval + max_pass_runtime_seconds(heartbeat))


def p90(values: Sequence[float]) -> float | None:
    if len(values) < MIN_GAP_SAMPLES:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(0.9 * len(ordered)) - 1, 0)]


def completion_gaps(completed_at: Sequence[datetime]) -> list[float]:
    ordered = sorted(completed_at)
    return [(b - a).total_seconds() for a, b in zip(ordered, ordered[1:], strict=False)]
