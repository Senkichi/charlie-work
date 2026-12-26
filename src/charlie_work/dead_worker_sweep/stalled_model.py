from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..config import OrchestratorConfig
from ..worker import WorkerView


@dataclass(frozen=True)
class StalledFacts:
    worker: WorkerView
    config: OrchestratorConfig
    now: datetime
    dry_run: bool


@dataclass(frozen=True)
class ReadAdapterProfile:
    issue: int


@dataclass(frozen=True)
class ProbeHealth:
    issue: int


@dataclass(frozen=True)
class ProbeRateLimitDefer:
    issue: int


@dataclass(frozen=True)
class KillTree:
    issue: int


@dataclass(frozen=True)
class KillOrphans:
    issue: int


@dataclass(frozen=True)
class ReleaseBlockedTool:
    issue: int


@dataclass(frozen=True)
class RecordFailure:
    issue: int
    fallback_kind: str = "stalled"


@dataclass(frozen=True)
class ProbeCompletedHandoff:
    issue: int


@dataclass(frozen=True)
class ReadLogTail:
    issue: int


STALLED_REQUEST_TYPES = (
    ReadAdapterProfile,
    ProbeHealth,
    ProbeRateLimitDefer,
    KillTree,
    KillOrphans,
    ReleaseBlockedTool,
    RecordFailure,
    ProbeCompletedHandoff,
    ReadLogTail,
)


@dataclass(frozen=True)
class AdapterFacts:
    over_budget: bool
    can_record_failure: bool
    can_release_blocked_tool: bool = False


@dataclass(frozen=True)
class HealthProbe:
    probe: Any
    health: Any
    next_inconclusive_count: int
    launch_stalled: bool = False


@dataclass(frozen=True)
class LogTail:
    last_line: str | None
    mtime: str


@dataclass(frozen=True)
class StampSidecar:
    issue: int
    fields: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class MarkBudgetExceeded:
    issue: int


@dataclass(frozen=True)
class RecordRoleQuota:
    issue: int
    until: str
    reason: str
    source: str


@dataclass(frozen=True)
class RecordPostMortem:
    issue: int


@dataclass(frozen=True)
class ThrottleArm:
    until: Any
    source: str
    reason: str
    adapter_kind: str


@dataclass(frozen=True)
class FailureStamp:
    issue: int
    kind: str
    adapter_kind: str


@dataclass(frozen=True)
class StateTxn:
    throttle: ThrottleArm | None = None
    stamp: FailureStamp | None = None
    event_kind: str | None = None
    event_payload: tuple[tuple[str, Any], ...] = ()


STALLED_COMMIT_TYPES = (
    StampSidecar,
    MarkBudgetExceeded,
    RecordRoleQuota,
    RecordPostMortem,
    StateTxn,
)


@dataclass(frozen=True)
class StalledPlan:
    requests: tuple[Any, ...]
    commits: tuple[Any, ...]
    done: bool
    entry: dict[str, int] | None
