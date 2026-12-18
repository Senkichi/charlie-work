"""Review claim model: owned fields, step values, and change values.

Pure data only. The package owns the Review claim policy vocabulary; this
module deliberately performs no I/O and reads no clock so every decision can
be tested as a value transformation.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CLAIM_FIELDS",
    "REARM_FIELDS",
    "ClaimChange",
    "ClaimStep",
    "DeployInterrupted",
    "LaunchAbandoned",
]

CLAIM_FIELDS: frozenset[str] = frozenset(
    {
        "review_dispatch_status",
        "review_dispatch_pending_at",
        "review_dispatched_at",
        "review_dispatch_failed_at",
        "reviewer_pid",
        "reviewer_process_start_time",
        "review_dispatch_attempt_count",
        "review_dispatch_attempt_last_head",
        "review_turn_limit_miss_streak",
        "review_log_unreadable_streak",
        "review_api_error_streak",
        "review_turn_limit_summary_posted",
        "review_miss_summary_posted",
        "review_dispatch_error",
        "review_effort_arm",
        "review_effort_used",
        "review_turn_cap",
        "review_reaped_for",
    }
)

REARM_FIELDS: frozenset[str] = frozenset(
    {
        "review_dispatch_attempt_count",
        "review_dispatch_attempt_last_head",
        "review_turn_limit_miss_streak",
        "review_log_unreadable_streak",
        "review_api_error_streak",
    }
)


@dataclass(frozen=True)
class LaunchAbandoned:
    """A claimed launch never ran: release the claim and refund the attempt."""


@dataclass(frozen=True)
class DeployInterrupted:
    """A self-deploy interrupted the Reviewer: release and refund (issue #2103)."""


ClaimStep = LaunchAbandoned | DeployInterrupted


@dataclass(frozen=True)
class ClaimChange:
    """The immutable field writes one Review claim step decided."""

    fields: Mapping[str, Any]
    counted: bool
    refunded: bool
    reason: str | None
    streak: int | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", types.MappingProxyType(dict(self.fields)))

    def over(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Apply these writes to ``record`` and return a new dict."""
        return {**record, **self.fields}
