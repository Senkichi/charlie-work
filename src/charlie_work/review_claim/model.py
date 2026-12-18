"""Review claim model: stages, owned fields, policy and step values.

Pure data only. The package owns the Review claim policy vocabulary; this
module deliberately performs no I/O and reads no clock so every decision can
be tested as a value transformation.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from charlie_work.config import ReviewDispatchConfig

__all__ = [
    "CLAIM_FIELDS",
    "REARM_FIELDS",
    "ClaimChange",
    "ClaimPolicy",
    "ClaimStage",
    "ClaimStep",
    "Claimed",
    "DeathCause",
    "DeployInterrupted",
    "LaunchAbandoned",
]


class ClaimStage(StrEnum):
    """The persisted stages of one Review claim."""

    PENDING = "review_dispatch_pending"
    DISPATCHED = "review_dispatch_dispatched"
    FAILED = "review_dispatch_failed"
    COMPLETED = "review_dispatch_completed"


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
class ClaimPolicy:
    """The Review claim bounds, projected from ``ReviewDispatchConfig``."""

    max_attempts: int = 3
    max_turn_limit_misses: int = 0
    max_log_unreadable: int = 0
    max_api_errors: int = 0

    @classmethod
    def from_config(cls, cfg: ReviewDispatchConfig) -> ClaimPolicy:
        return cls(
            max_attempts=cfg.max_review_dispatch_attempts,
            max_turn_limit_misses=cfg.max_consecutive_turn_limit_misses,
            max_log_unreadable=cfg.max_consecutive_review_log_unreadable,
            max_api_errors=cfg.max_consecutive_review_api_errors,
        )


class DeathCause(StrEnum):
    """The dead-Reviewer causes the claim policy distinguishes."""

    NO_VERDICT = "not_throttled"
    THROTTLED = "throttled"
    LOG_UNREADABLE = "undetermined"
    PROVIDER_API_ERROR = "provider_api_error"


@dataclass(frozen=True)
class Claimed:
    """A new pending Review claim."""

    at: str
    issue_number: int | None
    effort_arm: str | None
    effort_used: str | None
    turn_cap: int


@dataclass(frozen=True)
class LaunchAbandoned:
    """A claimed launch never ran: release the claim and refund the attempt."""


@dataclass(frozen=True)
class DeployInterrupted:
    """A self-deploy interrupted the Reviewer: release and refund (issue #2103)."""


ClaimStep = Claimed | LaunchAbandoned | DeployInterrupted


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
