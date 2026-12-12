"""The Local merge gate's pure surface.

Modules in this package import only the standard library and each other at
module top. Nothing in this package imports ``charlie_work.workflow`` or
``charlie_work.orchestration`` at module top -- the partial-import hazard of
issue #1798.
"""

from charlie_work.local_gate.model import (
    ABORT_STREAK_KEYS,
    ABORT_STREAK_LIMIT,
    CLAIM_KEYS,
    CLEARED_CLAIM,
    COUNTER_KEYS,
    DEFAULT_BOUNDS,
    GATE_UNESCALATE_KEYS,
    MAX_ORPHANS,
    MAX_RESYNCS,
    PASSED_KEYS,
    AbortStreak,
    GateBounds,
    GateClaim,
    GateCounters,
    GateState,
    RelaunchReason,
    abort_streak_updates,
    claim_updates,
    counter_updates,
    decode_gate,
)
from charlie_work.local_gate.decide import AbortStep, decide_left_approved
from charlie_work.local_gate.outcome import (
    LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES,
    SuiteOutcome,
    classify_suite_outcome,
    has_pytest_summary,
)

__all__ = [
    "ABORT_STREAK_KEYS",
    "ABORT_STREAK_LIMIT",
    "CLAIM_KEYS",
    "CLEARED_CLAIM",
    "COUNTER_KEYS",
    "DEFAULT_BOUNDS",
    "GATE_UNESCALATE_KEYS",
    "LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES",
    "MAX_ORPHANS",
    "MAX_RESYNCS",
    "PASSED_KEYS",
    "AbortStep",
    "AbortStreak",
    "GateBounds",
    "GateClaim",
    "GateCounters",
    "GateState",
    "RelaunchReason",
    "SuiteOutcome",
    "abort_streak_updates",
    "claim_updates",
    "classify_suite_outcome",
    "counter_updates",
    "decide_left_approved",
    "decode_gate",
    "has_pytest_summary",
]
