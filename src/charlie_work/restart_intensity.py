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
    """Parse ``entry["no_op_checkpoint_at"]``, if present and well-formed.

    Set by ``record_review`` (issue #1784) when a request_changes verdict
    lands against a genuinely advanced, reviewer-confirmed patch-id: it
    marks the moment after which ``redispatch_at``/``worker_death_at``
    describe the issue's CURRENT stall state, not whether the issue ever
    stalled at all. The raw arrays are never truncated to record this --
    they are shared inputs to several independent caps (the redispatch cap,
    the worker-death-loop cap, the launch-time no-op cap), not an
    issue-level no-op counter ``record_review`` alone owns -- so the
    checkpoint only narrows the window ``_windowed_redispatch_at`` and
    ``_windowed_worker_death_at`` apply at read time.
    """
    raw = entry.get("no_op_checkpoint_at")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _no_op_window_start(entry: dict[str, Any], *, window_minutes: int) -> datetime:
    """Return the effective window start for redispatch/death-at reads.

    The later of the ordinary rolling window and any no-op checkpoint on
    ``entry`` -- never earlier: a checkpoint only narrows the window, it
    cannot resurrect timestamps the ordinary rolling window already
    dropped.
    """
    window_start = datetime.now(UTC) - timedelta(minutes=window_minutes)
    checkpoint = _no_op_checkpoint(entry)
    if checkpoint is not None and checkpoint > window_start:
        return checkpoint
    return window_start


def _normalized_timestamps(raw: Any) -> list[str]:
    """Return ``raw`` filtered to well-formed ISO-8601 timestamp strings.

    Type/parse safety only — no time-window filtering. A shared building
    block for callers (``_credit_worker_death``) that must persist the
    *raw* history: only the windowed readers (``_windowed_redispatch_at``,
    ``_windowed_worker_death_at``) apply a rolling window, and that is a
    read-time concern (issue #1784 finding 4) — truncating at write time
    means a later ``watchdog.redispatch_window_minutes`` increase can never
    see timestamps an earlier, narrower window already discarded on write.
    """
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
    """Return the death count a death-loop escalation cap may safely use.

    ``worker_death_at`` can outgrow ``redispatch_at`` when a death is
    credited for a dispatch that was never itself counted as a redispatch
    (issue #1784 finding 3): the orphan sweep's "dead worker, PR still
    unreviewed" branch (``orphaned_worker_advanced_to_pr_open`` in
    ``workflow.py``) credits ``worker_death_at`` for any dead worker in
    that lane, including the ORIGINAL implementer dispatch -- which, unlike
    a rework redispatch, never stamps ``redispatch_at`` (see
    ``_credit_worker_death``'s docstring; that asymmetry is intentional and
    must not be "fixed" by stamping a phantom redispatch there instead).
    Left unpaired, a death-loop escalation (``dead_worker_reap.py``,
    ``state_dispatch_rework.py``) can fire before the issue has actually
    been redispatched that many times. Clamping to the smaller of the two
    counts keeps every death-loop cap consistent with the number of real
    redispatch attempts.
    """
    return min(len(worker_death_at), len(redispatch_at))


def _windowed_redispatch_at(
    entry: dict[str, Any],
    *,
    window_minutes: int,
) -> list[str]:
    """Return redispatch timestamps within the configured window, type-safely.

    Normalizes ``entry["redispatch_at"]`` to a list of strings, filtering out
    non-string entries and timestamps older than ``window_minutes`` from now
    (or older than a no-op checkpoint on ``entry``, if later -- see
    ``_no_op_window_start``). This prevents crashes when the persisted value
    is corrupted (e.g., a string instead of a list — ``list("abc")`` would
    yield individual characters that crash ``datetime.fromisoformat``).
    """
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
    """Return worker-death timestamps within the configured window, type-safely.

    Parallel to ``_windowed_redispatch_at`` but reads
    ``entry["worker_death_at"]`` — the list of timestamps recorded by the
    orphan sweep each time it recovers a dead rework worker whose PR head
    has not moved (issue #1134).  A death is not a no-op: the worker may
    have completed its work but died before pushing.  Counting deaths
    against the no-op rework cap mislabels salvageable stranded work as
    "worker produced nothing."  This helper lets the no-op cap check
    separate death redispatches from genuine no-op redispatches. Also
    respects a no-op checkpoint on ``entry`` (see ``_no_op_window_start``).
    """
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
    """Return pre-launch environment-block timestamps within the window.

    Parallel to ``_windowed_redispatch_at`` but reads
    ``entry["blocked_environment_at"]`` -- the list of timestamps recorded
    each time a rework/fresh dispatch fails at launch with a
    ``PRE_LAUNCH_BLOCKED_ENVIRONMENT_FAILURE_KINDS`` failure_kind (issue
    #1393).  These are pre-launch environment conflicts (e.g. a stale
    foreign worktree) that never started a worker session, so they must
    NOT count against the redispatch cap (which measures worker output,
    not environment hygiene).  A separate counter lets the dispatch layer
    escalate with the correct reason (``dispatch_blocked_environment``)
    and the blocking path after the same ``max_auto_redispatch`` budget.
    """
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
    """Return foreign-writer reap timestamps within the window.

    Issue #1423: parallel to ``_windowed_blocked_environment_at`` but reads
    ``entry["foreign_writer_reaps"]`` -- the list of timestamps recorded each
    time a ``worktree_foreign_writer`` block was auto-reaped at the
    blocked-environment cap exhaustion point (instead of escalating). Each
    successful reap resets ``blocked_environment_at`` to ``[]``, so without
    this separate cross-pass counter a persistently-blocked worktree would
    loop forever between reap and redispatch. The cap is enforced by the
    caller against ``watchdog.max_foreign_writer_reaps``; when the windowed
    count is at/over the cap, the caller escalates instead of reaping.
    """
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
