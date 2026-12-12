"""Pure decisions for the Local merge gate."""

from __future__ import annotations

from dataclasses import dataclass

from charlie_work.local_gate.model import DEFAULT_BOUNDS, AbortStreak, GateBounds


@dataclass(frozen=True)
class AbortStep:
    streak: AbortStreak
    escalate: bool
    detail: str | None


def decide_left_approved(
    streak: AbortStreak,
    reviewed_patch_id: str | None,
    bounds: GateBounds = DEFAULT_BOUNDS,
) -> AbortStep:
    """Decide the next "record left approved" abort streak and escalation."""
    count = streak.count
    if count and streak.patch_id != reviewed_patch_id:
        count = 0
    count += 1
    new_streak = AbortStreak(count=count, patch_id=reviewed_patch_id)
    escalate = count >= bounds.abort_streak_limit
    detail = None
    if escalate:
        detail = (
            f"local merge gate aborted {count} consecutive "
            "in-flight suites while the record's approved "
            "patch-id never changed (record keeps leaving "
            "'approved' after the gate claims it -- the "
            "zero-net-diff livelock shape, issue #2739)"
        )
    return AbortStep(streak=new_streak, escalate=escalate, detail=detail)
