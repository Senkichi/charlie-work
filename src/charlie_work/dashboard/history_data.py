from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

from .metrics import TABS, tab_results
from .metrics_base import MetricQuery, Series, open_dashboard_ro
from .takeaways import Compared, paired_assessments

RANGES: dict[str, tuple[timedelta, timedelta]] = {
    "24h": (timedelta(hours=24), timedelta(hours=1)),
    "7d": (timedelta(days=7), timedelta(hours=6)),
    "30d": (timedelta(days=30), timedelta(days=1)),
    "90d": (timedelta(days=90), timedelta(days=1)),
}
DEFAULT_RANGE = "7d"


def range_phrase(range_key: str) -> str:
    span = RANGES[range_key][0]
    hours = int(span.total_seconds() // 3600)
    return f"last {hours} hours" if hours < 48 else f"last {span.days} days"


log = logging.getLogger("charlie_work.dashboard")

TAB_KEYS: dict[str, str] = {name.lower(): name for name in TABS}
DEFAULT_TAB = next(iter(TAB_KEYS))
ERROR_TTL_SECONDS = 15.0


def pick_tab(raw: str | None) -> str:
    key = (raw or "").lower()
    return key if key in TAB_KEYS else DEFAULT_TAB


def pick_range(raw: str | None) -> str:
    key = (raw or "").lower()
    return key if key in RANGES else DEFAULT_RANGE


_GRID_EPOCH = date(2026, 1, 1)


def bucket_end(now: datetime, bucket: timedelta, tz: tzinfo | None = None) -> datetime:
    local = now.astimezone(tz)
    base = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if bucket >= timedelta(days=1):
        base -= timedelta(days=(base.date() - _GRID_EPOCH).days % (bucket // timedelta(days=1)))
    return (base + ((local - base) // bucket) * bucket).astimezone(UTC)


def range_query(range_key: str, now: datetime, tz: tzinfo | None = None) -> MetricQuery:
    span, bucket = RANGES[range_key]
    end = bucket_end(now, bucket, tz)
    return MetricQuery(end - span, end, bucket)


@dataclass(frozen=True)
class MetricData:
    metric_id: str
    series: tuple[Series, ...]
    takeaways: dict[str, str]
    compared: dict[str, Compared | None] = field(default_factory=dict)
    error: str | None = None
    error_kind: str = "internal"

    @property
    def headline(self) -> Series:
        return self.series[0]


@dataclass(frozen=True)
class HistoryView:
    tab: str
    range_key: str
    query: MetricQuery
    metrics: tuple[MetricData, ...]
    computed_at: datetime
    unclassified_kinds: tuple[str, ...] = ()

    def get(self, metric_id: str) -> MetricData | None:
        return next((m for m in self.metrics if m.metric_id == metric_id), None)


@dataclass(frozen=True)
class HistoryUnavailable:
    reason: str
    computed_at: datetime


HistoryResult = HistoryView | HistoryUnavailable


def _unclassified_kinds(db: sqlite3.Connection) -> tuple[str, ...]:
    row = db.execute("SELECT value FROM meta WHERE key = 'unclassified_kinds'").fetchone()
    if row is None:
        return ()
    try:
        stored = json.loads(row[0])
        return tuple(sorted({kind for counts in stored.values() for kind in counts}))
    except (ValueError, AttributeError, TypeError):
        return ()


def load_tab(db_path: Path | None, tab: str, range_key: str, now: datetime) -> HistoryResult:
    if db_path is None:
        return HistoryUnavailable("no dashboard.db is configured for this server", now)
    query = range_query(range_key, now)
    db, error = open_dashboard_ro(db_path)
    if db is None:
        return HistoryUnavailable(error or "dashboard.db unavailable", now)
    try:
        current = tab_results(db, TAB_KEYS[tab], query)
        prior = tab_results(db, TAB_KEYS[tab], query.prior())
        unclassified = _unclassified_kinds(db)
    except sqlite3.Error as exc:
        return HistoryUnavailable(f"cannot read {db_path}: {exc}", now)
    finally:
        db.close()
    metrics: list[MetricData] = []
    for mid, cur in current.items():
        pri = prior.get(mid, ())
        error = cur if isinstance(cur, Exception) else pri if isinstance(pri, Exception) else None
        kind = "data" if isinstance(error, ValueError) else "internal"
        if error is None:
            try:
                got = paired_assessments(cur, pri)
            except Exception as exc:  # noqa: BLE001 - a takeaway fault degrades one card
                log.exception("takeaway assessment failed: %s %s", tab, mid)
                error, kind = exc, "takeaway"
            else:
                metrics.append(
                    MetricData(
                        mid,
                        cur,
                        {name: text for name, (text, _) in got.items()},
                        {name: values for name, (_, values) in got.items()},
                    )
                )
        if error is not None:
            metrics.append(
                MetricData(mid, (), {}, error=f"{type(error).__name__}: {error}", error_kind=kind)
            )
    return HistoryView(tab, range_key, query, tuple(metrics), now, unclassified)


Loader = Callable[[str, str, datetime], HistoryResult]


class HistoryCache:
    def __init__(
        self,
        load: Loader,
        ttl: float,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load = load
        self._ttl = float(ttl)
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[float, HistoryResult]] = {}
        self._key_locks: dict[tuple[str, str], threading.Lock] = {}
        self.misses = 0

    def _fresh_hit(self, key: tuple[str, str], now_m: float) -> HistoryResult | None:
        with self._lock:
            hit = self._entries.get(key)
        if hit is None:
            return None
        ttl = self._ttl if isinstance(hit[1], HistoryView) else ERROR_TTL_SECONDS
        return hit[1] if now_m - hit[0] < min(ttl, self._ttl) else None

    def get(self, tab: str, range_key: str) -> HistoryResult:
        key = (pick_tab(tab), pick_range(range_key))
        if (hit := self._fresh_hit(key, self._monotonic())) is not None:
            return hit
        with self._lock:
            lock = self._key_locks.setdefault(key, threading.Lock())
        with lock:
            now_m = self._monotonic()
            if (hit := self._fresh_hit(key, now_m)) is not None:
                return hit
            with self._lock:
                self.misses += 1
            try:
                result = self._load(key[0], key[1], self._clock())
            except Exception as exc:  # noqa: BLE001 - a metric bug is a value on the page
                log.exception("history load failed: %s %s", *key)
                result = HistoryUnavailable(f"{type(exc).__name__}: {exc}", self._clock())
            with self._lock:
                self._entries[key] = (now_m, result)
            return result


def history_cache(db_path: Path | None, ttl: float, clock: Callable[[], datetime]) -> HistoryCache:
    return HistoryCache(lambda tab, rng, now: load_tab(db_path, tab, rng, now), ttl, clock)
