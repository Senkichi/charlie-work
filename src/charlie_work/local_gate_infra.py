"""Infra-vs-code classification for the local merge gate's suite outcomes (#2127).

The gate used to treat every non-ok suite outcome as a code defect and route
it to worker rework, consuming the merge-rework cap. Two outcomes are not code
defects and a worker cannot act on them:

* a **timeout** -- under host CPU contention the serial suite runs 2-3x
  slower, so wall clock measures the host, not the code;
* a **summary-less death** -- the runner (or its process tree) was killed
  externally mid-run: no pytest terminal summary, no traceback.

``classify_suite_outcome`` now lives in ``charlie_work.local_gate.outcome``
and is re-exported here. It separates them by a pure test on the log tail: a
real pytest run that *finished* (pass or fail) always prints a terminal
summary / short-summary / INTERNALERROR / interruption / collection-error
marker. When unsure the classifier answers ``CODE_FAILURE`` -- a false
"infra" verdict wastes a suite relaunch, a false "code" verdict is the
pre-#2127 behavior.

``derived_suite_timeout`` replaces the flat 3600s limit with
``clamp(4 x median(recent ok durations))`` so the limit follows the suite's
real baseline instead of a constant.
"""

from __future__ import annotations

import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from charlie_work import local_suite_runner
from charlie_work.instrumentation import query_events

# The classifier names moved to the pure local_gate package; this module
# re-exports them so every pre-move importer keeps working.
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


def gate_episode_counters(resync: int, orphan: int, infra: int) -> dict[str, int]:
    """A launch's per gate episode relaunch counters, keyed by their lane-record field names."""
    return {
        "local_suite_resync_count": resync,
        "local_suite_orphan_count": orphan,
        "local_suite_infra_relaunch_count": infra,
    }


def derived_suite_timeout(results: list[dict[str, Any]]) -> int:
    """``clamp(4 x median(last <=10 ok durations), 3600, 10800)``; 3600 when <3 samples.

    Malformed entries (``ok`` not true, missing/non-positive/non-numeric
    duration) are ignored. "Last" is by ``ended_at`` (ISO strings sort
    chronologically); entries without one sort oldest.
    """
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
    """Every parseable per-PR ``suite-result.json`` under the gate dir.

    A result without ``ended_at`` gets its file mtime as an ISO fallback so
    recency ordering never depends on a field the wrapper may omit.
    """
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
    """Recent ok-suite durations from the durable ``local_suite_ok`` events.

    Per-PR result dirs are pruned after merge, so only ``events.db`` (next to
    ``state.json``) retains enough history to derive a baseline. Never raises:
    any read failure degrades to ``[]``.
    """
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
    """The in-flight suite time limit for the gate under ``dispatches_dir``.

    Samples come from ``local_suite_ok`` events in the ``events.db`` beside
    ``state_path``; per-PR result files are only a fallback when no such
    event exists (or ``state_path`` is not given).
    """
    results = read_event_results(state_path) if state_path is not None else []
    if not results:
        results = read_gate_results(dispatches_dir)
    return derived_suite_timeout(results)
