"""Pure Review claim decisions.

``step`` maps one claim step to the exact field writes it implies. It performs
no I/O and reads no clock; callers supply both the record projection and any
timestamps inside the step value.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from charlie_work.review_claim.model import (
    ClaimChange,
    ClaimPolicy,
    ClaimStage,
    ClaimStep,
    Claimed,
)
from charlie_work.state import without_review_dispatch_claim

__all__ = ["step"]


def step(
    record: Mapping[str, Any], s: ClaimStep, policy: ClaimPolicy | None = None
) -> ClaimChange:
    """Decide the field writes for one Review claim step."""
    n = int(record.get("review_dispatch_attempt_count", 0))
    if isinstance(s, Claimed):
        fields: dict[str, Any] = {}
        if s.issue_number is not None:
            fields["issue_number"] = s.issue_number
        fields.update(
            {
                "review_dispatch_status": ClaimStage.PENDING.value,
                "review_dispatch_pending_at": s.at,
                "review_dispatched_at": None,
                "review_dispatch_failed_at": None,
                "reviewer_pid": None,
                "reviewer_process_start_time": None,
                "review_dispatch_attempt_count": n + 1,
                "review_turn_limit_summary_posted": False,
                "review_miss_summary_posted": False,
                "review_effort_arm": s.effort_arm,
                "review_effort_used": s.effort_used,
                "review_turn_cap": s.turn_cap,
            }
        )
        return ClaimChange(fields, counted=False, refunded=False, reason=None, streak=None)

    fields = dict(without_review_dispatch_claim({}))
    if n > 0:
        fields["review_dispatch_attempt_count"] = n - 1
    return ClaimChange(fields, counted=False, refunded=n > 0, reason=None, streak=None)
