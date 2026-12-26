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
    PENDING = "review_dispatch_pending"
    DISPATCHED = "review_dispatch_dispatched"
    FAILED = "review_dispatch_failed"
    COMPLETED = "review_dispatch_completed"


class DeathCause(StrEnum):
    NO_VERDICT = "not_throttled"
    THROTTLED = "throttled"
    LOG_UNREADABLE = "undetermined"
    PROVIDER_API_ERROR = "provider_api_error"


class PolicyRequired(ValueError): ...


@dataclass(frozen=True)
class ClaimPolicy:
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
    at: str
    issue_number: int | None
    effort_arm: str | None
    effort_used: str | None
    turn_cap: int


@dataclass(frozen=True)
class Launched:
    at: str
    pid: int
    process_start_time: float | None


@dataclass(frozen=True)
class LaunchFailed:
    at: str
    error: str


@dataclass(frozen=True)
class LaunchAbandoned: ...


@dataclass(frozen=True)
class ReviewerDied:
    cause: DeathCause
    failed_at: str


@dataclass(frozen=True)
class DeployInterrupted: ...


@dataclass(frozen=True)
class VerdictMissed:
    reason: str


@dataclass(frozen=True)
class VerdictRecorded: ...


@dataclass(frozen=True)
class PacketBuilt:
    head: str | None


@dataclass(frozen=True)
class WentStale:
    stage: Literal["pending", "dispatched", "unclaimed"]
    failed_at: str


@dataclass(frozen=True)
class CapExhausted:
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
    stage: Literal["pending", "dispatched"]
    claim_at: str | None
    stale: bool
    would_reap: bool


@dataclass(frozen=True)
class ClaimChange:
    fields: Mapping[str, Any]
    counted: bool
    refunded: bool
    reason: str | None
    streak: int | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", types.MappingProxyType(dict(self.fields)))

    def over(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return {**record, **self.fields}
