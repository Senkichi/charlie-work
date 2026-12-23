from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from .config import (
    DETERMINISTIC_ESCALATION_FAILURE_KINDS,
    DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS,
    WatchdogConfig,
)
from .throttle_signatures import is_provider_throttle_failure
from .worker_fate import persisted_failure


def _no_op_checkpoint(entry: dict[str, Any]) -> datetime | None:
    raw = entry.get("no_op_checkpoint_at")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _no_op_window_start(entry: dict[str, Any], *, window_minutes: int) -> datetime:
    window_start = datetime.now(UTC) - timedelta(minutes=window_minutes)
    checkpoint = _no_op_checkpoint(entry)
    if checkpoint is not None and checkpoint > window_start:
        return checkpoint
    return window_start


def _normalized_timestamps(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            continue
        try:
            datetime.fromisoformat(t.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue
        result.append(t)
    return result


def _paired_death_count(
    *,
    redispatch_at: list[str],
    worker_death_at: list[str],
) -> int:
    return min(len(worker_death_at), len(redispatch_at))


def _windowed_redispatch_at(
    entry: dict[str, Any],
    *,
    window_minutes: int,
) -> list[str]:
    raw = entry.get("redispatch_at")
    if not isinstance(raw, list):
        return []
    window_start = _no_op_window_start(entry, window_minutes=window_minutes)
    result: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            continue
        try:
            if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start:
                result.append(t)
        except (ValueError, AttributeError):
            continue
    return result


def _windowed_worker_death_at(
    entry: dict[str, Any],
    *,
    window_minutes: int,
) -> list[str]:
    raw = entry.get("worker_death_at")
    if not isinstance(raw, list):
        return []
    window_start = _no_op_window_start(entry, window_minutes=window_minutes)
    result: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            continue
        try:
            if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start:
                result.append(t)
        except (ValueError, AttributeError):
            continue
    return result


def _windowed_blocked_environment_at(
    entry: dict[str, Any],
    *,
    window_minutes: int,
) -> list[str]:
    raw = entry.get("blocked_environment_at")
    if not isinstance(raw, list):
        return []
    now = datetime.now(UTC)
    window_start = now - timedelta(minutes=window_minutes)
    result: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            continue
        try:
            if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start:
                result.append(t)
        except (ValueError, AttributeError):
            continue
    return result


def _windowed_foreign_writer_reaps(
    entry: dict[str, Any],
    *,
    window_minutes: int,
) -> list[str]:
    raw = entry.get("foreign_writer_reaps")
    if not isinstance(raw, list):
        return []
    now = datetime.now(UTC)
    window_start = now - timedelta(minutes=window_minutes)
    result: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            continue
        try:
            if datetime.fromisoformat(t.replace("Z", "+00:00")) >= window_start:
                result.append(t)
        except (ValueError, AttributeError):
            continue
    return result


class Moment(StrEnum):
    BEFORE_NEXT_ATTEMPT = "before_next_attempt"
    AFTER_THIS_ATTEMPT = "after_this_attempt"


class Cap(StrEnum):
    DETERMINISTIC = "deterministic"
    REDISPATCH = "redispatch"
    NO_OP = "no_op"
    WORKER_DEATH_LOOP = "worker_death_loop"
    BLOCKED_ENVIRONMENT = "blocked_environment"


class Remedy(StrEnum):
    REAP_FOREIGN_WRITER = "reap_foreign_writer"
    SALVAGE_STRANDED_COMMITS = "salvage_stranded_commits"


@dataclass(frozen=True)
class RestartCaps:
    max_auto_redispatch: int
    max_foreign_writer_reaps: int
    window_minutes: int


@dataclass(frozen=True)
class RestartHistory:
    redispatch_at: tuple[str, ...] = ()
    worker_death_at: tuple[str, ...] = ()
    blocked_environment_at: tuple[str, ...] = ()
    foreign_writer_reaps: tuple[str, ...] = ()
    last_death_was_throttle: bool = False


@dataclass(frozen=True)
class Exhausted:
    cap: Cap
    reason_class: str
    count: int
    remedy: Remedy | None = None


@dataclass(frozen=True)
class EscalationClass:
    immediate: bool
    reason_class: str


def escalation_class(failure_kind: str | None) -> EscalationClass:
    terminal = failure_kind in DETERMINISTIC_ESCALATION_FAILURE_KINDS
    judgment = failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
    return EscalationClass(
        immediate=terminal or judgment,
        reason_class="judgment" if judgment else "mechanical",
    )


def restart_caps(watchdog: WatchdogConfig) -> RestartCaps:
    return RestartCaps(
        max_auto_redispatch=watchdog.max_auto_redispatch,
        max_foreign_writer_reaps=watchdog.max_foreign_writer_reaps,
        window_minutes=watchdog.redispatch_window_minutes,
    )


def read_restart_history(entry: object, *, window_minutes: int) -> RestartHistory | None:
    if not isinstance(entry, dict):
        return None
    return RestartHistory(
        redispatch_at=tuple(_windowed_redispatch_at(entry, window_minutes=window_minutes)),
        worker_death_at=tuple(_windowed_worker_death_at(entry, window_minutes=window_minutes)),
        blocked_environment_at=tuple(
            _windowed_blocked_environment_at(entry, window_minutes=window_minutes)
        ),
        foreign_writer_reaps=tuple(
            _windowed_foreign_writer_reaps(entry, window_minutes=window_minutes)
        ),
        last_death_was_throttle=persisted_failure(entry).is_throttle,
    )


def over_cap(count: int, cap: int, *, moment: Moment) -> bool:
    if moment is Moment.BEFORE_NEXT_ATTEMPT:
        return count + 1 > cap
    return count > cap


def judge_blocked_environment(
    history: RestartHistory, caps: RestartCaps, *, moment: Moment
) -> Exhausted | None:
    n = len(history.blocked_environment_at)
    if not over_cap(n, caps.max_auto_redispatch, moment=moment):
        return None
    remedy = (
        Remedy.REAP_FOREIGN_WRITER
        if len(history.foreign_writer_reaps) < caps.max_foreign_writer_reaps
        else None
    )
    return Exhausted(Cap.BLOCKED_ENVIRONMENT, "mechanical", n, remedy)


def judge_stall(
    history: RestartHistory,
    caps: RestartCaps,
    *,
    moment: Moment,
    death_kind: str | None = None,
) -> Exhausted | None:
    cls = escalation_class(death_kind)
    if cls.immediate:
        return Exhausted(Cap.DETERMINISTIC, cls.reason_class, len(history.redispatch_at))
    if history.last_death_was_throttle or is_provider_throttle_failure(death_kind):
        return None
    redispatch_at = list(history.redispatch_at)
    worker_death_at = list(history.worker_death_at)
    no_op = max(0, len(redispatch_at) - len(worker_death_at))
    paired = _paired_death_count(
        redispatch_at=redispatch_at,
        worker_death_at=worker_death_at,
    )

    def no_op_verdict() -> Exhausted | None:
        if over_cap(no_op, caps.max_auto_redispatch, moment=moment):
            return Exhausted(Cap.NO_OP, "mechanical", no_op)
        return None

    def death_loop_verdict() -> Exhausted | None:
        if over_cap(paired, caps.max_auto_redispatch, moment=moment):
            return Exhausted(
                Cap.WORKER_DEATH_LOOP,
                "mechanical",
                paired,
                Remedy.SALVAGE_STRANDED_COMMITS,
            )
        return None

    if moment is Moment.BEFORE_NEXT_ATTEMPT:
        return no_op_verdict() or death_loop_verdict()
    return death_loop_verdict() or no_op_verdict()


def judge_redispatch(
    attempt_count: int,
    caps: RestartCaps,
    *,
    moment: Moment = Moment.AFTER_THIS_ATTEMPT,
    failure_kind: str | None = None,
    throttle_exempt: bool = False,
) -> Exhausted | None:
    cls = escalation_class(failure_kind)
    if cls.immediate:
        return Exhausted(Cap.DETERMINISTIC, cls.reason_class, attempt_count)
    if throttle_exempt:
        return None
    if over_cap(attempt_count, caps.max_auto_redispatch, moment=moment):
        return Exhausted(Cap.REDISPATCH, cls.reason_class, attempt_count)
    return None
