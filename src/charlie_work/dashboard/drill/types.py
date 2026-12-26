from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path

from ..metrics_base import open_dashboard_ro
from ..now_types import FlowStage, NeedsMeItem, RepoFreshness, RepoWorkers, RunnerRepo
from ..pages.now_fmt import valid_slug
from ..timeutil import local_iso

MAX_NUMBER = 10**9


@dataclass(frozen=True)
class DrillError:
    code: str
    message: str


def check_slug(slug: str) -> DrillError | None:
    if not isinstance(slug, str) or not valid_slug(slug):
        return DrillError("invalid", "not a repo slug (expected owner/name)")
    return None


def check_number(n: object) -> DrillError | None:
    if isinstance(n, bool) or not isinstance(n, int) or not 0 < n <= MAX_NUMBER:
        return DrillError("invalid", "number must be a positive integer")
    return None


def local_text(ts: str | None, tz: tzinfo | None) -> str | None:
    if not ts:
        return None
    try:
        return local_iso(ts, tz)
    except ValueError:
        return ts


def open_history(path: Path) -> tuple[sqlite3.Connection | None, DrillError | None]:
    conn, err = open_dashboard_ro(path)
    if conn is None:
        return None, DrillError("unavailable", f"history unavailable: {err}")
    return conn, None


def history_start(db: sqlite3.Connection, source: str) -> str | None:
    try:
        row = db.execute("SELECT MIN(first_ts) FROM coverage WHERE source = ?", (source,))
        value = row.fetchone()
    except sqlite3.Error:
        return None
    return value[0] if value and value[0] else None


@dataclass(frozen=True)
class LoopPassRow:
    correlation_id: str
    started_at: str | None
    started_local: str | None
    completed_at: str | None
    completed_local: str | None
    ok: bool | None
    elapsed_seconds: float | None
    error_count: int
    merge_count: int
    review_count: int


@dataclass(frozen=True)
class MergeRow:
    ts: str
    ts_local: str | None
    issue: int | None
    pr: int | None
    evidence: str
    approx: bool


@dataclass(frozen=True)
class EscalationRow:
    ts: str
    ts_local: str | None
    issue: int | None
    pr: int | None
    event_kind: str
    reason: str | None
    detail: str | None


@dataclass(frozen=True)
class RepoDrill:
    slug: str
    freshness: RepoFreshness | None
    stages: tuple[FlowStage, ...]
    needs_me: tuple[NeedsMeItem, ...]
    workers: RepoWorkers | None
    reviewers: RepoWorkers | None
    runners: RunnerRepo | None
    history_error: str | None
    history_from: str | None
    passes: tuple[LoopPassRow, ...]
    merges: tuple[MergeRow, ...]
    escalations: tuple[EscalationRow, ...]


@dataclass(frozen=True)
class TimelineEntry:
    ts: str
    ts_local: str | None
    category: str
    label: str
    detail: str | None
    event_kind: str
    approx: bool
    issue: int | None
    pr: int | None


@dataclass(frozen=True)
class StageTime:
    stage: str
    seconds: float
    visits: int
    open_now: bool


@dataclass(frozen=True)
class StageSpan:
    stage: str
    start: str
    end: str
    seconds: float
    open_now: bool


@dataclass(frozen=True)
class CurrentState:
    stage: str | None
    title: str | None
    labels: tuple[str, ...]
    pr: int | None
    review_decision: str | None
    is_draft: bool | None
    as_of: datetime | None


@dataclass(frozen=True)
class IssueDrill:
    kind: str
    repo: str
    number: int
    issue: int | None
    prs: tuple[int, ...]
    current: CurrentState | None
    timeline: tuple[TimelineEntry, ...]
    stage_times: tuple[StageTime, ...]
    lead_seconds: float | None
    approx: bool
    history_from: str | None
    known: bool
    spans: tuple[StageSpan, ...] = ()


@dataclass(frozen=True)
class PassEvent:
    id: int
    ts: str
    ts_local: str | None
    level: str
    kind: str
    issue: int | None
    pr: int | None
    preview: str


@dataclass(frozen=True)
class PassDrill:
    repo: str
    correlation_id: str
    events: tuple[PassEvent, ...]
    truncated: bool
    level_counts: tuple[tuple[str, int], ...]
    started_at: str | None
    completed_at: str | None
    ok: bool | None
    elapsed_seconds: float | None
