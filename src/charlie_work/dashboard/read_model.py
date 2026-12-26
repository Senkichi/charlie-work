from __future__ import annotations

import dataclasses
import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .now_model import build_now_model
from .now_types import FindingLike, NowModel, SourcesRead

log = logging.getLogger("charlie_work.dashboard")

Collect = Callable[[datetime], "tuple[SourcesRead, Sequence[FindingLike]]"]
RollupRun = Callable[[datetime], Sequence[str]]
Clock = Callable[[], datetime]


@dataclass(frozen=True)
class ModelState:
    model: NowModel | None = None
    collected_at: datetime | None = None
    collector_error: str | None = None
    collector_failing_since: datetime | None = None
    rollup_errors: tuple[str, ...] = ()
    rolled_up_at: datetime | None = None
    last_attempt_at: datetime | None = None
    collector_dead: str | None = None
    sources: SourcesRead | None = field(default=None, metadata={"plain": False})


STALL_MULTIPLIER = 3.0


def collector_stall(state: ModelState, now: datetime, interval: float) -> str | None:
    if state.collector_dead:
        return f"collector thread died: {state.collector_dead}"
    if state.last_attempt_at is None:
        return None
    silent = (now - state.last_attempt_at).total_seconds()
    if silent > STALL_MULTIPLIER * interval:
        return (
            f"collector stalled: last tick started {int(silent)}s ago (interval {int(interval)}s)"
        )
    return None


class ReadModel:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = ModelState()

    def get(self) -> ModelState:
        with self._lock:
            return self._state

    def update(self, **changes: Any) -> ModelState:
        with self._lock:
            self._state = dataclasses.replace(self._state, **changes)
            return self._state


def refresh_model(holder: ReadModel, collect: Collect, clock: Clock) -> None:
    now = clock()
    holder.update(last_attempt_at=now)
    try:
        sources_read, findings = collect(now)
        model = build_now_model(sources_read, now, findings)
    except Exception as exc:
        log.warning("dashboard collector failed: %s: %s", type(exc).__name__, exc)
        prior = holder.get()
        holder.update(
            collector_error=f"{type(exc).__name__}: {exc}",
            collector_failing_since=prior.collector_failing_since or now,
        )
        return
    holder.update(
        model=model,
        sources=sources_read,
        collected_at=now,
        collector_error=None,
        collector_failing_since=None,
    )


def refresh_rollup(holder: ReadModel, rollup: RollupRun, clock: Clock) -> None:
    now = clock()
    try:
        errors = tuple(rollup(now))
    except Exception as exc:
        log.warning("dashboard rollup failed: %s: %s", type(exc).__name__, exc)
        errors = (f"{type(exc).__name__}: {exc}",)
    holder.update(rollup_errors=errors, rolled_up_at=now)


def _loop(
    stop: threading.Event,
    interval: float,
    step: Callable[[], None],
    on_death: Callable[[BaseException], None] | None = None,
) -> None:
    try:
        while True:
            step()
            if stop.wait(interval):
                return
    except BaseException as exc:  # noqa: BLE001 - thread boundary: surface, never vanish
        log.error("dashboard worker died: %s: %s", type(exc).__name__, exc)
        if on_death is not None:
            on_death(exc)


def start_workers(
    holder: ReadModel,
    stop: threading.Event,
    *,
    collect: Collect,
    rollup: RollupRun | None,
    collector_interval: float,
    rollup_interval: float,
    clock: Clock,
) -> tuple[threading.Thread, ...]:
    def collector_died(exc: BaseException) -> None:
        holder.update(collector_dead=f"{type(exc).__name__}: {exc}")

    plan: list[tuple[str, float, Callable[[], None], Callable[[BaseException], None] | None]] = [
        (
            "dashboard-collector",
            collector_interval,
            lambda: refresh_model(holder, collect, clock),
            collector_died,
        )
    ]
    if rollup is not None:
        plan.append(
            (
                "dashboard-rollup",
                rollup_interval,
                lambda: refresh_rollup(holder, rollup, clock),
                None,
            )
        )
    threads = tuple(
        threading.Thread(target=_loop, args=(stop, iv, step, died), name=name, daemon=True)
        for name, iv, step, died in plan
    )
    for t in threads:
        t.start()
    return threads


def to_plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_plain(getattr(value, f.name))
            for f in dataclasses.fields(value)
            if f.metadata.get("plain", True)
        }
    if isinstance(value, dict):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value
