"""Typed model for the Local merge gate's lane-record keys and values.

These record keys are a cross-version contract, because during a self-deploy
an old and a new supervisor read each other's claims, so a key is never
renamed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from charlie_work.local_gate.outcome import LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES

CLAIM_KEYS = (
    "local_suite_pid",
    "local_suite_process_start_time",
    "local_suite_started_at",
    "local_suite_log",
    "local_suite_gate_dir",
    "local_suite_head",
    "local_suite_base_sha",
    "local_suite_argv",
)
COUNTER_KEYS = (
    "local_suite_resync_count",
    "local_suite_orphan_count",
    "local_suite_infra_relaunch_count",
)
PASSED_KEYS = ("local_suite_passed_head", "local_suite_passed_base")
ABORT_STREAK_KEYS = ("local_gate_abort_streak", "local_gate_abort_streak_patch_id")
GATE_UNESCALATE_KEYS = COUNTER_KEYS + ABORT_STREAK_KEYS

# Bounds on the two self-healing relaunch paths. ``resync`` covers a base (or
# head) that keeps moving under the suite; ``orphan`` covers a runner that
# died without writing a result. Both are per-gate-episode counters: the
# launch write sets them explicitly, and only a terminal resolution (merge /
# rework / escalation) ends the episode. Unbounded relaunches would silently
# burn suite-hours on a repo that can never converge -- at the bound the gate
# escalates the infrastructure anomaly like any other local_merge_error.
MAX_RESYNCS = 3
MAX_ORPHANS = 3

# Issue #2739: bound on consecutive "record left approved with a suite in
# flight" aborts under an unchanged ``reviewed_patch_id``. The zero-net-diff
# livelock's signature was exactly that abort firing once per review cycle
# (rebuild -> re-approve -> sync-merge head move -> abort) against the same
# approved content. The landed short-circuit makes the loop unreachable, but
# if the shape ever re-forms some other way the streak escalates it
# mechanically instead of burning a reviewer cycle per pass forever. A
# patch-id change -- genuinely new content re-entered review -- re-baselines
# the count.
ABORT_STREAK_LIMIT = 3


@dataclass(frozen=True)
class GateBounds:
    max_resyncs: int = MAX_RESYNCS
    max_orphans: int = MAX_ORPHANS
    max_infra_relaunches: int = LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
    abort_streak_limit: int = ABORT_STREAK_LIMIT


DEFAULT_BOUNDS = GateBounds()


class RelaunchReason(StrEnum):
    NEW = "new"
    RESYNC = "resync"
    ORPHAN = "orphaned_gate"
    INFRA = "infra_relaunch"


@dataclass(frozen=True)
class GateCounters:
    resync: int = 0
    orphan: int = 0
    infra: int = 0

    def bumped(self, reason: RelaunchReason) -> GateCounters:
        """Increment one counter; resetting its siblings would let alternation evade the bounds."""
        if reason is RelaunchReason.RESYNC:
            return replace(self, resync=self.resync + 1)
        if reason is RelaunchReason.ORPHAN:
            return replace(self, orphan=self.orphan + 1)
        if reason is RelaunchReason.INFRA:
            return replace(self, infra=self.infra + 1)
        raise ValueError(f"no relaunch counter for reason {reason!r}")


@dataclass(frozen=True)
class GateClaim:
    pid: int | None
    process_start_time: float | None
    started_at: str | None
    log: str | None
    gate_dir: str | None
    head: str | None
    base_sha: str | None
    argv: tuple[str, ...] | None


@dataclass(frozen=True)
class AbortStreak:
    count: int = 0
    patch_id: str | None = None


@dataclass(frozen=True)
class GateState:
    claim: GateClaim | None
    counters: GateCounters
    passed_head: str | None
    passed_base: str | None
    abort_streak: AbortStreak


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def decode_gate(record: Mapping[str, Any]) -> GateState:
    """Decode one lane record into the gate's typed state, tolerating malformed values."""
    stored_pid = record.get("local_suite_pid")
    claim = None
    if stored_pid:
        stored_argv = record.get("local_suite_argv")
        claim = GateClaim(
            pid=stored_pid if isinstance(stored_pid, int) and stored_pid > 0 else None,
            process_start_time=record.get("local_suite_process_start_time"),
            started_at=record.get("local_suite_started_at"),
            log=record.get("local_suite_log"),
            gate_dir=record.get("local_suite_gate_dir"),
            head=record.get("local_suite_head"),
            base_sha=record.get("local_suite_base_sha"),
            argv=tuple(stored_argv) if isinstance(stored_argv, (list, tuple)) else None,
        )
    return GateState(
        claim=claim,
        counters=GateCounters(
            resync=_int_or_zero(record.get("local_suite_resync_count")),
            orphan=_int_or_zero(record.get("local_suite_orphan_count")),
            infra=_int_or_zero(record.get("local_suite_infra_relaunch_count")),
        ),
        passed_head=record.get("local_suite_passed_head"),
        passed_base=record.get("local_suite_passed_base"),
        abort_streak=AbortStreak(
            count=_int_or_zero(record.get("local_gate_abort_streak")),
            patch_id=record.get("local_gate_abort_streak_patch_id"),
        ),
    )


def claim_updates(claim: GateClaim, counters: GateCounters) -> dict[str, Any]:
    """Encode one claim and its episode counters in lane-record key order."""
    updates: dict[str, Any] = dict(
        zip(
            CLAIM_KEYS,
            (
                claim.pid,
                claim.process_start_time,
                claim.started_at,
                claim.log,
                claim.gate_dir,
                claim.head,
                claim.base_sha,
                list(claim.argv) if claim.argv is not None else None,
            ),
            strict=True,
        )
    )
    updates.update(counter_updates(counters))
    return updates


def counter_updates(counters: GateCounters) -> dict[str, int]:
    """Encode the episode counters under their lane-record keys."""
    return dict(zip(COUNTER_KEYS, (counters.resync, counters.orphan, counters.infra), strict=True))


# Clearing writes None to each key -- a cleared field is indistinguishable
# from an unlaunched one, which lets launch treat resolved/crashed gates uniformly.
CLEARED_CLAIM: Mapping[str, None] = MappingProxyType({key: None for key in CLAIM_KEYS})


def abort_streak_updates(streak: AbortStreak) -> dict[str, Any]:
    """Encode the abort streak under its lane-record keys."""
    return dict(zip(ABORT_STREAK_KEYS, (streak.count, streak.patch_id), strict=True))
