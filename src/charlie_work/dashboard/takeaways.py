from __future__ import annotations

import statistics
from datetime import timedelta

from .metrics_base import Point, Series, parse_ts, pooled

MIN_SAMPLE = 5
MIN_BUCKETS = 2
MIN_BUCKET_N = 5
FLAT_BELOW = 0.05
DRIVER_SHARE = 0.5
_DAY = timedelta(days=1)


def _span(series: Series) -> timedelta:
    return parse_ts(series.window_end) - parse_ts(series.window_start)


def _window_label(span: timedelta) -> str:
    days = span / _DAY
    return f"{int(days)}d" if days == int(days) else f"{int(span.total_seconds() // 3600)}h"


def _value(
    points: tuple[Point, ...],
    kind: str,
    span: timedelta,
    *,
    samples: tuple[float, ...] = (),
    bucket_n: dict[str, float] | None = None,
    min_bucket_n: int = MIN_BUCKET_N,
) -> float | None:
    if not points:
        return None
    if kind == "count":
        return sum(v for _, v in points) / (span / _DAY)
    if kind == "duration" and samples:
        return float(statistics.median(samples))
    if not bucket_n:
        return statistics.fmean(v for _, v in points)
    rows = [(v, n) for ts, v in points if (n := bucket_n.get(ts, 0)) >= min_bucket_n]
    if not rows:
        return None
    return sum(v * n for v, n in rows) / sum(n for _, n in rows)


def _ready_buckets(series: Series, min_bucket_n: int) -> int:
    if not series.bucket_n or (series.kind == "duration" and series.samples):
        return len(series.points)
    return sum(1 for ts, _ in series.points if series.bucket_n.get(ts, 0) >= min_bucket_n)


def _pct(change: float) -> int:
    return int(abs(change) * 100 + 0.5 + 1e-9)


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _headline_label(series: Series) -> str:
    base = series.label or series.name
    return f"{base}/day" if series.kind == "count" else base


def _comparable(repo: str, current: Series, prior: Series) -> bool:
    cov = current.repo_coverage.get(repo) or prior.repo_coverage.get(repo)
    tol = timedelta(seconds=current.bucket_seconds)
    if cov is not None and parse_ts(cov[0]) > parse_ts(prior.window_start) + tol:
        return False
    if current.kind != "count":
        return bool(current.per_repo.get(repo)) and bool(prior.per_repo.get(repo))
    return True


def _repo_value(series: Series, repo: str, span: timedelta, min_bucket_n: int) -> float | None:
    return _value(
        series.per_repo.get(repo, ()),
        series.kind,
        span,
        samples=series.samples.get(repo, ()),
        bucket_n=series.repo_bucket_n.get(repo),
        min_bucket_n=min_bucket_n,
    )


def _driver(
    current: Series, prior: Series, delta: float, span: timedelta, min_bucket_n: int
) -> str | None:
    moves: dict[str, float] = {}
    repos = set(current.per_repo) | set(prior.per_repo)
    for repo in sorted(r for r in repos if _comparable(r, current, prior)):
        cur = _repo_value(current, repo, span, min_bucket_n)
        pri = _repo_value(prior, repo, span, min_bucket_n)
        if current.kind != "count" and (cur is None or pri is None):
            continue
        moves[repo] = (cur or 0.0) - (pri or 0.0)
    total = sum(abs(m) for m in moves.values())
    if len(moves) < 2 or total == 0:
        return None
    repo, move = max(moves.items(), key=lambda kv: (abs(kv[1]), kv[0]))
    if (move > 0) != (delta > 0) or abs(move) / total < DRIVER_SHARE:
        return None
    return repo


def _gap(current: Series, prior: Series) -> str | None:
    tol = timedelta(seconds=current.bucket_seconds)
    start = current.coverage_start
    end = current.coverage_end
    if start is None or end is None:
        return None
    if parse_ts(start) > parse_ts(prior.window_start) + tol:
        return f"not comparable: {current.name} starts {start[:10]}"
    if parse_ts(end) < parse_ts(current.window_end) - tol:
        return f"data ends {end}"
    return None


def takeaway(
    current: Series,
    prior: Series,
    *,
    min_sample: int = MIN_SAMPLE,
    min_bucket_n: int = MIN_BUCKET_N,
) -> str:
    return assess(current, prior, min_sample=min_sample, min_bucket_n=min_bucket_n)[0]


Compared = tuple[float, float]


def assess(
    current: Series,
    prior: Series,
    *,
    min_sample: int = MIN_SAMPLE,
    min_bucket_n: int = MIN_BUCKET_N,
) -> tuple[str, Compared | None]:
    text, values = _headline(current, prior, min_sample, min_bucket_n)
    if values is None:
        return text, None
    scale = current.bucket_seconds / _DAY.total_seconds() if current.kind == "count" else 1.0
    return text, (values[0] * scale, values[1] * scale)


def _headline(
    current: Series, prior: Series, min_sample: int, min_bucket_n: int
) -> tuple[str, Compared | None]:
    span = _span(current)
    if _span(prior) != span or prior.window_end != current.window_start:
        raise ValueError("prior must be the equal window ending where current starts")
    label = _headline_label(current)
    if current.not_instrumented:
        return f"{label}: not instrumented yet", None
    gap = _gap(current, prior)
    if gap:
        return (
            gap if gap.startswith("not comparable") else f"{label}: no trend claimed, {gap}"
        ), None
    window = _window_label(span)
    cur_v = _value(
        current.points,
        current.kind,
        span,
        samples=pooled(current),
        bucket_n=current.bucket_n,
        min_bucket_n=min_bucket_n,
    )
    pri_v = _value(
        prior.points,
        prior.kind,
        span,
        samples=pooled(prior),
        bucket_n=prior.bucket_n,
        min_bucket_n=min_bucket_n,
    )
    suffix = (" (approx.)" if current.approx else "") + (" (partial)" if current.partial else "")
    if current.kind == "count" and pri_v == 0 and cur_v is not None:
        return _from_zero(label, cur_v, window, suffix), (cur_v, 0.0)
    not_enough = f"{label}: not enough data vs prior {window}"
    if (
        current.kind != "count"
        and min(_ready_buckets(current, min_bucket_n), _ready_buckets(prior, min_bucket_n))
        < MIN_BUCKETS
    ):
        return not_enough, None
    if cur_v is None or pri_v is None or min(current.n, prior.n) < min_sample:
        return not_enough, None
    if pri_v == 0:
        return _from_zero(label, cur_v, window, suffix), (cur_v, pri_v)
    change = (cur_v - pri_v) / pri_v
    if abs(change) < FLAT_BELOW:
        sign = "+" if change >= 0 else "-"
        return f"{label} flat vs prior {window} ({sign}{_pct(change)}%){suffix}", (cur_v, pri_v)
    arrow = "↑" if change > 0 else "↓"
    text = f"{label} {arrow}{_pct(change)}% vs prior {window}"
    driver = _driver(current, prior, cur_v - pri_v, span, min_bucket_n)
    return text + (f", driven by {driver}" if driver else "") + suffix, (cur_v, pri_v)


def _from_zero(label: str, cur_v: float, window: str, suffix: str) -> str:
    if cur_v == 0:
        return f"{label} unchanged at 0 vs prior {window}{suffix}"
    return f"{label} up from 0 to {_number(cur_v)} vs prior {window}{suffix}"


NO_PRIOR = "not enough data"


def paired_takeaways(current: tuple[Series, ...], prior: tuple[Series, ...]) -> dict[str, str]:
    return {name: text for name, (text, _) in paired_assessments(current, prior).items()}


def paired_assessments(
    current: tuple[Series, ...], prior: tuple[Series, ...]
) -> dict[str, tuple[str, Compared | None]]:
    old = {s.name: s for s in prior}
    return {s.name: assess(s, old[s.name]) if s.name in old else (NO_PRIOR, None) for s in current}
