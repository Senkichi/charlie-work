from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Confidence(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ReservationStatus(str, Enum):
    HELD = "held"
    RUNNING = "running"
    CONSUMED = "consumed"
    RELEASED = "released"
    EXPIRED = "expired"
    FAILED_QUOTA = "failed_quota"


@dataclass(frozen=True)
class WorkSource:
    id: str
    kind: str
    uri: str
    ingested_at: str
    metadata_json: str


@dataclass(frozen=True)
class WorkItem:
    id: str
    source_id: str
    title: str
    body_excerpt: str
    capability_tags: tuple[str, ...]  # noqa: E501 -- JSON list on disk; tuple in-memory (D-06 + RESEARCH Pattern 3)
    metadata_json: str
    created_at: str


@dataclass(frozen=True)
class WorkChunk:
    id: str
    work_item_id: str
    sequence: int
    summary: str
    estimated_input_tokens: int
    estimated_output_tokens: int
    capability_tags: tuple[str, ...]
    dependency_ids: tuple[str, ...]
    status: str
    blocked_reason: str | None
    blocked_until: str | None
    metadata_json: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class CapacityModel:
    provider_id: str
    model_id: str
    dimension: str
    window_semantics: str
    window_seconds: int
    limit_value: float
    safety_margin: float
    confidence: str
    source: str
    citation: str
    last_adjustment_reason: str | None
    updated_at: str


@dataclass(frozen=True)
class QuotaReservation:
    id: str
    provider_id: str
    model_id: str
    dimension: str
    window_semantics: str
    window_start: str
    window_end: str
    amount: float
    status: str
    work_chunk_id: str | None
    attempt_id: str | None
    created_at: str
    updated_at: str
    expires_at: str


@dataclass(frozen=True)
class ExecutionAttempt:
    id: str
    chunk_id: str
    planner_session_id: str
    provider_id: str
    model_id: str
    reservation_id: str | None
    status: str
    exit_code: int | None
    quota_feedback_json: str | None
    started_at: str
    finished_at: str | None


@dataclass(frozen=True)
class ScheduleDecision:
    chunk_id: str
    provider_id: str | None
    model_id: str | None
    reason: str  # noqa: E501 -- enumerated literal set kept on one line for grep: scheduled | no_capacity | cooldown | ack_missing | dependency_unresolved | checkpoint | context_limit
    capability_fit: float
    quota_waste: float
    decided_at: str
