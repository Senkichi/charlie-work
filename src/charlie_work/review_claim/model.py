"""Review claim model: owned fields, step values, and change values.

Pure data only. The package owns the Review claim policy vocabulary; this
module deliberately performs no I/O and reads no clock so every decision can
be tested as a value transformation.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

__all__ = [
    "CLAIM_FIELDS",
    "REARM_FIELDS",
    "CapExhausted",
    "ClaimChange",
    "ClaimPolicy",
    "ClaimStage",
    "ClaimStep",
    "Claimed",
    "DeathCause",
    "DeployInterrupted",
    "LaunchAbandoned",
    "LaunchFailed",
    "Launched",
    "PacketBuilt",
    "PolicyRequired",
    "ReapView",
    "ReviewerDied",
    "VerdictMissed",
    "VerdictRecorded",
    "WentStale",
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


class ClaimStage(StrEnum):
    """The on-disk values of ``review_dispatch_status``."""

    PENDING = "review_dispatch_pending"
    DISPATCHED = "review_dispatch_dispatched"
    FAILED = "review_dispatch_failed"
    COMPLETED = "review_dispatch_completed"


class DeathCause(StrEnum):
    """Why a dead Reviewer produced no verdict."""

    NO_VERDICT = "not_throttled"
    THROTTLED = "throttled"
    LOG_UNREADABLE = "undetermined"
    PROVIDER_API_ERROR = "provider_api_error"


class PolicyRequired(ValueError):
    """A Review claim step that needs caps was evaluated without them."""


@dataclass(frozen=True)
class ClaimPolicy:
    """Review claim caps, named for the policy rather than one config section."""

    max_attempts: int = 3
    max_turn_limit_misses: int = 0
    max_log_unreadable: int = 0
    max_api_errors: int = 0

    @classmethod
    def from_config(cls, cfg: Any) -> ClaimPolicy:
        return cls(
            max_attempts=cfg.max_review_dispatch_attempts,
            max_turn_limit_misses=cfg.max_consecutive_turn_limit_misses,
            max_log_unreadable=cfg.max_consecutive_review_log_unreadable,
            max_api_errors=cfg.max_consecutive_review_api_errors,
        )


@dataclass(frozen=True)
class Claimed:
    """A new Reviewer claim was taken; its launch facts were resolved once."""

    at: str
    issue_number: int | None
    effort_arm: str | None
    effort_used: str | None
    turn_cap: int


@dataclass(frozen=True)
class Launched:
    """A claimed Reviewer launch returned a live process identity."""

    at: str
    pid: int
    process_start_time: float | None


@dataclass(frozen=True)
class LaunchFailed:
    """A claimed Reviewer launch failed as a per-PR failure value."""

    at: str
    error: str


@dataclass(frozen=True)
class LaunchAbandoned:
    """A claimed launch never ran: release the claim and refund the attempt."""


@dataclass(frozen=True)
class ReviewerDied:
    """A Reviewer exited without a verdict; ``failed_at`` is its Sidecar start."""

    cause: DeathCause
    failed_at: str


@dataclass(frozen=True)
class DeployInterrupted:
    """A self-deploy interrupted the Reviewer: release and refund (issue #2103)."""


@dataclass(frozen=True)
class VerdictMissed:
    """A Reviewer session ended without a Verdict; ``reason`` is its miss kind."""

    reason: str


@dataclass(frozen=True)
class VerdictRecorded:
    """A Verdict was recorded: complete the Review claim and reset its streaks."""


@dataclass(frozen=True)
class PacketBuilt:
    """A Review packet was built for ``head``."""

    head: str | None


@dataclass(frozen=True)
class WentStale:
    """An open or never-claimed Review claim aged past its stale timeout."""

    stage: Literal["pending", "dispatched", "unclaimed"]
    failed_at: str


@dataclass(frozen=True)
class CapExhausted:
    """A Review claim cap escalated: fail the claim and keep the attempt spent."""

    at: str


ClaimStep = (
    Claimed
    | Launched
    | LaunchFailed
    | LaunchAbandoned
    | ReviewerDied
    | DeployInterrupted
    | VerdictMissed
    | VerdictRecorded
    | PacketBuilt
    | WentStale
    | CapExhausted
)


@dataclass(frozen=True)
class ReapView:
    """One row of the claim-level reap view."""

    stage: Literal["pending", "dispatched"]
    claim_at: str | None
    stale: bool
    would_reap: bool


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
