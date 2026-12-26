"""The foreman pass — one deterministic iteration over every foreman (#3122).

``charlie scheme`` drives this module. A pass is design §7: for each foreman
in ``active`` or ``degraded`` state, evaluate the wake predicate, apply the
deferral bounds, and run a Turn (Collect → Decide → Apply → bookkeeping)
where the predicate holds. The fleet's supervise loop spawns ``charlie
scheme`` as a child process every ``foreman.pass_interval_minutes`` and never
waits on it — the pass exits after one iteration.

Locking is two byte-range file locks (``file_lock.py``, non-blocking,
released on process death): ``foremen/pass.lock`` makes at most one pass —
and so at most one Decide — run at a time, and ``foremen/<name>/turn.lock``
is held for a foreman's whole Turn so its Turns never overlap. A pass that
cannot take a foreman's lock moves on to the next foreman.

A Turn's disk record under ``turns/<turn_id>/`` is the resume journal:
``briefing.md`` and ``turn.json`` (cursors, fingerprint, signal flag, decide
usage) land at Collect, ``actions.json`` before Apply, and ``complete.json``
only after the journal/state bookkeeping lands. A ``turn-*`` directory with
``actions.json`` but no ``complete.json`` is a crash survivor — the next pass
resumes it at Apply and never asks the model again. ``dry-*`` directories are
``--dry-run`` artifacts and never resume.

Failure accounting (design §10): a failed Collect/Decide/Apply increments
``consecutive_failures`` and writes ``foreman_turn_failed``; three in a row
move the foreman to ``faulted`` and raise a report item. A failed
``--dry-run`` Turn still writes ``foreman_turn_failed`` but counts nothing —
no counter, no state change, no item, no notify (issue #3234). A deferred
Decide (provider throttle/quota, chain exhausted) is a
``foreman_wake_deferred`` instead — nothing increments. A successful Turn
resets the counter.

The Turn machinery itself lives in ``turn.py`` and the wake predicate in
``wake.py`` — both were split out under the file-size ratchet (#3123, #3124
rework); this module re-exports the public surface so ``pass_run.X``
spellings keep working.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .. import layout
from ..config_validation import ConfigError
from ..file_lock import try_acquire_byte_range_lock
from ..fleet_pause import fleet_pause_pending
from ..foreman_config import ForemanConfig
from ..global_config import load_layered_config
from ..instrumentation import log_event
from . import ForemanPassOutcome, Result
from . import limits as flimits
from . import paths as fpaths
from . import store
from .collect import load_foreman
from .turn import (  # noqa: F401 -- deliberate re-export (moved under the file-size ratchet; the pass's public surface stays put)
    EVENT_TURN_COMPLETED,
    EVENT_TURN_FAILED,
    FAULT_LIMIT,
    TURN_RETENTION,
    _resumable_turn,
    _run_turn,
)
from .wake import (  # noqa: F401 -- deliberate re-export (moved under the file-size ratchet; the pass's public surface stays put)
    DEFER_DECIDE,
    DEFER_FLEET_PAUSED,
    DEFER_MAX_TURNS,
    DEFER_MIN_INTERVAL,
    DEFER_STALE_SNAPSHOT,
    EVENT_WAKE_DEFERRED,
    WAKE_INBOX,
    WAKE_ITEM_ANSWER,
    WAKE_LIFECYCLE,
    WAKE_QUIET,
    WAKE_REPORT_DUE,
    WAKE_RESUME,
    WAKE_SIGNAL,
    _deferral_reason,
    _emit_deferred,
    _today,
    wake_reason,
)

#: The fleet-level "a foreman pass ran" heartbeat signal (design §10's
#: "foreman pass not seen for twice its interval" alarm); written to the
#: fleet events.db by ``run_pass`` — a literal, not an alias, so the
#: event-kind scanner resolves the emit site.
EVENT_PASS_COMPLETED = "foreman_pass_completed"


@dataclass(frozen=True)
class PassResult:
    """The whole pass: per-foreman outcomes plus pass-level short-circuits."""

    outcomes: tuple[ForemanPassOutcome, ...] = ()
    locked: bool = False  # another pass holds foremen/pass.lock
    disabled: bool = False  # foreman.enabled is false — the pass is a no-op


# --- the pass -----------------------------------------------------------------


def _pass_one(
    fleet_dir: Path,
    name: str,
    *,
    fleet_paused: bool,
    dry_run: bool,
    no_decide: bool,
    probe_paused: bool,
    now: datetime,
    foreman_config: ForemanConfig,
) -> ForemanPassOutcome:
    """Wake-evaluate and (maybe) run one foreman's Turn this pass."""
    loaded = load_foreman(fleet_dir, name)
    if not loaded.ok:
        return ForemanPassOutcome(name, "failed", detail=loaded.error)
    foreman = loaded.value
    # ``--dry-run --only <name>`` is the probation preview (design §16): a
    # paused foreman may dry-run a Turn (nothing applies) while live Turns
    # stay stopped. ``done``/``faulted`` still skip, and a fleet-wide dry
    # run skips paused foremen exactly the way the live pass does.
    if foreman.state.state not in ("active", "degraded") and not (
        probe_paused and foreman.state.state == "paused"
    ):
        return ForemanPassOutcome(name, "skipped", reason=f"state:{foreman.state.state}")

    # Structural limits first (design §10, issue #3123): breaker, unattended
    # limit, and the once-per-foreman verdict are evaluated at the start of
    # each pass so a transition applies to the Turn about to run. A
    # just-degraded foreman still runs Turns — degraded gates arming, not
    # planning — so the rest of the pass continues with the updated state.
    # --dry-run skips the evaluation entirely: like the pass-completed event
    # and Apply itself, a dry pass must not persist degraded state, raise
    # items, or set forced_arming on a live foreman.
    if not dry_run:
        flimits.evaluate_limits(
            foreman, fleet_dir=fleet_dir, breaker=foreman_config.breaker, now=now
        )

    # A crash survivor is outstanding work the pass owes the foreman — it
    # wakes the foreman even when no predicate fires (design §8.3).
    resume_id = None if dry_run else _resumable_turn(foreman.root)
    reason = wake_reason(foreman, now=now)
    if resume_id is None and reason is None:
        return ForemanPassOutcome(name, "idle")
    wake = reason or WAKE_RESUME

    deferral = _deferral_reason(foreman, fleet_paused=fleet_paused, now=now)
    if deferral is not None:
        _emit_deferred(foreman, reason=deferral, wake=wake, detail=None)
        return ForemanPassOutcome(name, "deferred", reason=deferral)

    lock = try_acquire_byte_range_lock(fpaths.turn_lock_path(foreman.root))
    if lock is None:
        return ForemanPassOutcome(name, "skipped", reason="turn lock held")
    try:
        return _run_turn(
            foreman,
            resume_id=resume_id,
            wake=wake,
            dry_run=dry_run,
            no_decide=no_decide,
            now=now,
        )
    finally:
        lock.release()


def run_pass(
    fleet_dir: Path,
    *,
    only: str | None = None,
    dry_run: bool = False,
    no_decide: bool = False,
    now: datetime | None = None,
) -> Result[PassResult]:
    """Run one foreman pass over ``fleet_dir``; every failure is a value.

    ``only`` restricts the pass to one named foreman. ``dry_run`` runs
    Collect + Decide and reports what Apply would do with no effect;
    ``no_decide`` (``--dry-run`` only) stops after writing ``briefing.md``.
    """
    if no_decide and not dry_run:
        return Result(error="--no-decide requires --dry-run")
    fleet_dir = Path(fleet_dir)
    now = now or datetime.now(UTC)

    # The repo slot resolves to ``<fleet_dir>/orchestrator.config.yaml``, which
    # never exists — the pass reads only the global layer, which is also the
    # only layer allowed to hold the host-wide ``foreman:`` section.
    try:
        config = load_layered_config(fleet_dir, None, fleet_dir_override=str(fleet_dir))
    except (ConfigError, OSError) as exc:
        return Result(error=f"config failed to load: {exc}")
    foreman_config = getattr(config, "foreman", None)
    if foreman_config is None:
        foreman_config = ForemanConfig()
    if not getattr(foreman_config, "enabled", True):
        return Result(value=PassResult(disabled=True))

    if only is not None:
        resolved = store.resolve_foreman(fleet_dir, only)
        if not resolved.ok:
            return Result(error=resolved.error)
        names = [only]
    else:
        names = [name for name, _root in store.list_foremen(fleet_dir)]
    if not names:
        return Result(value=PassResult())

    pass_lock = try_acquire_byte_range_lock(fpaths.pass_lock_path(fleet_dir))
    if pass_lock is None:
        return Result(value=PassResult(locked=True))
    try:
        paused = fleet_pause_pending(str(fleet_dir))
        outcomes = tuple(
            _pass_one(
                fleet_dir,
                name,
                fleet_paused=paused,
                dry_run=dry_run,
                no_decide=no_decide,
                probe_paused=dry_run and only is not None,
                now=now,
                foreman_config=foreman_config,
            )
            for name in names
        )
        result = PassResult(outcomes=outcomes)
        if not dry_run:
            # The fleet-level "a pass ran" signal the heartbeat's
            # pass-freshness alarm reads (design §10, issue #3123); siblings
            # of supervisor-heartbeat.json land in the fleet events.db.
            # write-gate-exempt(issue=3123): fleet-level event, no write_gate receiver — mirrors the completed pass into the fleet events.db like foreman_pass_start_failed.
            log_event(  # event-consumer: audit-only — the alarm recomputes from the event ts
                layout.state_file_path(fleet_dir),
                EVENT_PASS_COMPLETED,
                {
                    "foremen": len(outcomes),
                    "outcomes": {
                        o.outcome: sum(1 for x in outcomes if x.outcome == o.outcome)
                        for o in outcomes
                    },
                },
            )
        return Result(value=result)
    finally:
        pass_lock.release()


__all__ = [
    "DEFER_DECIDE",
    "DEFER_FLEET_PAUSED",
    "DEFER_MAX_TURNS",
    "DEFER_MIN_INTERVAL",
    "DEFER_STALE_SNAPSHOT",
    "EVENT_PASS_COMPLETED",
    "EVENT_TURN_COMPLETED",
    "EVENT_TURN_FAILED",
    "EVENT_WAKE_DEFERRED",
    "FAULT_LIMIT",
    "ForemanPassOutcome",
    "PassResult",
    "TURN_RETENTION",
    "WAKE_INBOX",
    "WAKE_ITEM_ANSWER",
    "WAKE_LIFECYCLE",
    "WAKE_QUIET",
    "WAKE_REPORT_DUE",
    "WAKE_RESUME",
    "WAKE_SIGNAL",
    "run_pass",
    "wake_reason",
]
