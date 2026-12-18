"""The one owner of every Restart-intensity cap comparison.

No caller picks ``>`` or ``>=`` for itself. A caller names the moment it is
at, and this module owns the comparison, the no-op and paired-death
arithmetic, the throttle and deterministic-kind rules, which tally wins when
both are over the cap, and which remedy goes with which cap:

* ``Moment.BEFORE_NEXT_ATTEMPT`` -- the attempt being judged is not in the
  tally, so ``over_cap`` compares ``count + 1 > cap`` (equivalently,
  ``count >= cap``). At this moment ``judge_stall`` tests the no-op tally
  before the paired death count.
* ``Moment.AFTER_THIS_ATTEMPT`` -- the caller already added its stamp, so
  ``over_cap`` compares ``count > cap``. At this moment ``judge_stall``
  tests the paired death count before the no-op tally.

The two precedence orders are deliberately different: they are the orders the
dispatch pre-checks and the dead-worker sweep restore already enforce.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .config import (
    DETERMINISTIC_ESCALATION_FAILURE_KINDS,
    DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS,
    WatchdogConfig,
)
from .dispatch_selection import (
    _windowed_blocked_environment_at,
    _windowed_foreign_writer_reaps,
    _windowed_redispatch_at,
    _windowed_worker_death_at,
)
from .no_op_checkpoint import _paired_death_count
from .throttle_signatures import is_provider_throttle_failure
from .worker_fate import persisted_failure


class Moment(StrEnum):
    BEFORE_NEXT_ATTEMPT = "before_next_attempt"  # the attempt being judged is not in the tally
    AFTER_THIS_ATTEMPT = "after_this_attempt"  # the caller already added its stamp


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
    """The windowed Restart-intensity tallies for one issue entry.

    BEFORE callers get all four lists from :func:`read_restart_history` (only
    the first two are floored by the no-op checkpoint), and AFTER callers
    build the history from the lists they have just stamped. For the sweep
    restore ``worker_death_at`` is the windowed tally (since issue 3358), not
    the raw history.
    """

    redispatch_at: tuple[str, ...] = ()
    worker_death_at: tuple[str, ...] = ()
    blocked_environment_at: tuple[str, ...] = ()
    foreign_writer_reaps: tuple[str, ...] = ()
    last_death_was_throttle: bool = False


@dataclass(frozen=True)
class Exhausted:
    cap: Cap
    reason_class: str  # "mechanical" | "judgment"
    count: int  # the tally that tripped, as the caller counted it
    remedy: Remedy | None = None


@dataclass(frozen=True)
class EscalationClass:
    """Whether a failure kind escalates on first sight, and as which reason class."""

    immediate: bool
    reason_class: str  # "judgment" | "mechanical"


def escalation_class(failure_kind: str | None) -> EscalationClass:
    """Classify ``failure_kind`` against the two deterministic-escalation sets.

    Issue #783: a deterministic launch/process failure is mechanical. Issue
    #807: a deterministic judgment failure (genuine local commits) is judgment,
    and wins when a kind is in both sets.
    """
    terminal = failure_kind in DETERMINISTIC_ESCALATION_FAILURE_KINDS
    judgment = failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
    return EscalationClass(
        immediate=terminal or judgment,
        reason_class="judgment" if judgment else "mechanical",
    )


def restart_caps(watchdog: WatchdogConfig) -> RestartCaps:
    """Copy the Restart-intensity knobs out of the watchdog config."""
    return RestartCaps(
        max_auto_redispatch=watchdog.max_auto_redispatch,
        max_foreign_writer_reaps=watchdog.max_foreign_writer_reaps,
        window_minutes=watchdog.redispatch_window_minutes,
    )


def read_restart_history(entry: object, *, window_minutes: int) -> RestartHistory | None:
    """Read the four windowed Restart-intensity histories from a state entry.

    ``None`` unless ``entry`` is a dict. Corrupt lists are the window readers'
    concern: they skip non-list values, non-string items and unparseable stamps.
    """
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
    """Whether ``count`` exhausts ``cap`` at the caller's moment."""
    if moment is Moment.BEFORE_NEXT_ATTEMPT:
        return count + 1 > cap
    return count > cap


def judge_blocked_environment(
    history: RestartHistory, caps: RestartCaps, *, moment: Moment
) -> Exhausted | None:
    """Judge the blocked-environment tally, including its foreign-writer remedy."""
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
    """Judge the no-op and worker-death-loop tallies in the moment's order."""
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
    """Judge one redispatch count, with deterministic kinds ahead of the cap."""
    cls = escalation_class(failure_kind)
    if cls.immediate:
        return Exhausted(Cap.DETERMINISTIC, cls.reason_class, attempt_count)
    if throttle_exempt:
        return None
    if over_cap(attempt_count, caps.max_auto_redispatch, moment=moment):
        return Exhausted(Cap.REDISPATCH, cls.reason_class, attempt_count)
    return None
