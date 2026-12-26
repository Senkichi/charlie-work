from __future__ import annotations

import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from charlie_work import local_suite_runner
from charlie_work.instrumentation import query_events

from charlie_work.local_gate.outcome import (  # noqa: F401
    LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES,
    SuiteOutcome,
    classify_suite_outcome,
    has_pytest_summary,
)

DEFAULT_SUITE_TIMEOUT_SECONDS = 3600
MAX_SUITE_TIMEOUT_SECONDS = 10800
TIMEOUT_MEDIAN_MULTIPLIER = 4
MIN_TIMEOUT_SAMPLES = 3
MAX_TIMEOUT_SAMPLES = 10


def derived_suite_timeout(results: list[dict[str, Any]]) -> int:
    samples: list[tuple[str, float]] = []
    for result in results:
        duration = result.get("duration_seconds") if isinstance(result, dict) else None
        if (
            not isinstance(result, dict)
            or result.get("ok") is not True
            or isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or duration <= 0
        ):
            continue
        ended = result.get("ended_at")
        samples.append((ended if isinstance(ended, str) else "", float(duration)))
    recent = sorted(samples, key=lambda s: s[0], reverse=True)[:MAX_TIMEOUT_SAMPLES]
    if len(recent) < MIN_TIMEOUT_SAMPLES:
        return DEFAULT_SUITE_TIMEOUT_SECONDS
    derived = TIMEOUT_MEDIAN_MULTIPLIER * statistics.median(d for _, d in recent)
    return int(min(MAX_SUITE_TIMEOUT_SECONDS, max(DEFAULT_SUITE_TIMEOUT_SECONDS, round(derived))))


def read_gate_results(dispatches_dir: Path) -> list[dict[str, Any]]:
    gate_root = local_suite_runner.suite_gate_paths(dispatches_dir, 0).gate_dir.parent
    results: list[dict[str, Any]] = []
    try:
        pr_dirs = [d for d in gate_root.glob("pr-*") if d.is_dir()]
    except OSError:
        return results
    for pr_dir in pr_dirs:
        try:
            paths = local_suite_runner.suite_gate_paths(dispatches_dir, int(pr_dir.name[3:]))
            result = local_suite_runner.read_gate_result(paths)
            if result is None:
                continue
            if not isinstance(result.get("ended_at"), str):
                mtime = paths.result.stat().st_mtime
                result = {**result, "ended_at": datetime.fromtimestamp(mtime, UTC).isoformat()}
        except (ValueError, OSError):
            continue
        results.append(result)
    return results


def read_event_results(state_path: Path) -> list[dict[str, Any]]:
    try:
        events = query_events(state_path, kind="local_suite_ok", limit=MAX_TIMEOUT_SAMPLES)
    except Exception:  # noqa: BLE001 -- instrumentation reads must never break the gate
        return []
    results: list[dict[str, Any]] = []
    for event in events:
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict):
            continue
        results.append(
            {
                "ok": True,
                "duration_seconds": payload.get("duration_seconds"),
                "ended_at": event.get("ts"),
            }
        )
    return results


def effective_suite_timeout(dispatches_dir: Path, state_path: Path | None = None) -> int:
    results = read_event_results(state_path) if state_path is not None else []
    if not results:
        results = read_gate_results(dispatches_dir)
    return derived_suite_timeout(results)
