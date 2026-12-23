from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ..config import LabelConfig
from .sources import JsonRead, SnapshotRead


class FindingLike(Protocol):
    check: str
    repo: str
    severity: str
    detail: str
    facts: Mapping[str, Any]


@dataclass(frozen=True)
class RepoRead:
    key: str
    repo_root: str
    snapshot: SnapshotRead
    reviewers_live: int | None = None
    worker_cap: int | None = None
    review_cap: int | None = None
    escalated_since: tuple[tuple[int, datetime], ...] = ()


@dataclass(frozen=True)
class ForemanItemRead:
    foreman: str
    item_id: str
    kind: str
    text: str
    command: str | None
    recommended: int | None
    created_at: datetime | None


@dataclass(frozen=True)
class SourcesRead:
    repos: tuple[RepoRead, ...]
    labels: LabelConfig = field(default_factory=LabelConfig)
    global_worker_cap: int | None = None
    global_review_cap: int | None = None
    runner_allocation: Mapping[str, Any] | None = None
    runner_busy: Mapping[str, int] = field(default_factory=dict)
    supervisor_heartbeat: JsonRead | None = None
    pause: Mapping[str, Any] | None = None
    done_24h: int | None = None
    collector_interval_seconds: float = 30.0
    snapshot_gap_p90_seconds: float | None = None
    foreman_items: tuple[ForemanItemRead, ...] = ()


@dataclass(frozen=True)
class RepoFreshness:
    repo: str
    snapshot_written_at: datetime | None
    age_seconds: float | None
    stale: bool
    error: str | None


@dataclass(frozen=True)
class NeedsMeItem:
    kind: str
    severity: str
    repo: str
    age_seconds: float | None
    reason: str
    command: str | None
    as_of_snapshot: bool
    secondary_command: str | None = None
    number: int | None = None
    group: str = "Exceptions"


NEEDS_ME_GROUPS = (
    "Exceptions",
    "Awaiting your verdict",
    "Human needed",
    "Operator queue",
    "Foremen",
)


@dataclass(frozen=True)
class GroupSummary:
    group: str
    count: int
    oldest_age_seconds: float | None


@dataclass(frozen=True)
class FlowStage:
    name: str
    label: str | None
    count: int
    as_of_snapshot: bool = True


@dataclass(frozen=True)
class RepoFlow:
    repo: str
    stages: tuple[FlowStage, ...]
    need_you: int


@dataclass(frozen=True)
class UnreachableReason:
    reason: str
    count: int
    examples: tuple[str, ...]
    as_of_snapshot: bool = True


@dataclass(frozen=True)
class FlowModel:
    stages: tuple[FlowStage, ...]
    done_24h: int | None
    not_dispatchable: tuple[UnreachableReason, ...]


@dataclass(frozen=True)
class RepoWorkers:
    repo: str
    live: int
    cap: int | None


@dataclass(frozen=True)
class RunnerRepo:
    repo: str
    capacity: int
    online: int
    busy: int | None
    parked: int
    demand: int


@dataclass(frozen=True)
class CapacityModel:
    workers_live: int
    workers_cap: int | None
    workers_by_repo: tuple[RepoWorkers, ...]
    reviewers_live: int | None
    reviewers_cap: int | None
    reviewers_by_repo: tuple[RepoWorkers, ...]
    runners: tuple[RunnerRepo, ...]
    runners_age_seconds: float | None
    runners_stale: bool
    capped_demand_now: bool
    capped_repos: tuple[str, ...]


@dataclass(frozen=True)
class NowTotals:
    ready_issues: int
    active_issues: int
    open_linked_prs: int
    unlinked_prs: int
    live_workers: int


@dataclass(frozen=True)
class NowModel:
    generated_at: datetime
    stale_threshold_seconds: float
    freshness: tuple[RepoFreshness, ...]
    needs_me: tuple[NeedsMeItem, ...]
    flow: FlowModel
    capacity: CapacityModel
    totals: NowTotals
    repos: tuple[RepoFlow, ...] = ()
    needs_me_groups: tuple[GroupSummary, ...] = ()
