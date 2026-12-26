from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .metrics_base import MetricQuery, Sample, Series, SeriesSpec, make_series, parse_ts
from .metrics_coverage import _NON_REPO_SOURCES

EXACT_KINDS = ("lifecycle_transition", "ready_observed")
_VERDICTS = ("verdict_approved", "verdict_request_changes", "verdict_blocked")
_PR_OPENED = ("pr_opened_by_worker", "pr_opened_by_salvage", "pr_open_after_dead_worker")
APPROX_STAGES: dict[str, tuple[str, ...]] = {
    "in_progress": ("dispatched",),
    "pr_open": _PR_OPENED,
    "reviewing": ("review_claimed",),
    "needs_rework": ("verdict_request_changes",),
}
STAGES = tuple(APPROX_STAGES)
STAGE_NAMES = {
    "in_progress": "In progress",
    "pr_open": "PR open",
    "reviewing": "Reviewing",
    "needs_rework": "Needs rework",
}
_LIFECYCLE_KINDS = ("lifecycle_transition", "ready_observed", "reconcile", "dispatch")
_HOURS = 3600.0


@dataclass(frozen=True)
class _Ms:
    ts: str
    source: str
    key: tuple
    name: str
    exact: bool


def exact_cutover(db: sqlite3.Connection) -> str | None:
    row = db.execute(
        "SELECT MIN(first_ts) FROM coverage WHERE kind = 'lifecycle_transition'"
    ).fetchone()
    return row[0] if row and row[0] else None


def _load(db: sqlite3.Connection, q: MetricQuery) -> list[_Ms]:
    rows = db.execute(
        "SELECT ts, source, issue, pr, milestone, event_kind FROM issue_milestones"
        " WHERE ts < ? ORDER BY ts, src_id, seq",
        (q.end_iso,),
    ).fetchall()
    pr_issue = {(s, pr): i for _, s, i, pr, _, _ in rows if i is not None and pr is not None}
    out = []
    for ts, source, issue, pr, name, kind in rows:
        if issue is None and pr is not None:
            issue = pr_issue.get((source, pr))
        key = ("issue", issue) if issue is not None else ("pr", pr)
        out.append(_Ms(ts, source, key, name, kind in EXACT_KINDS))
    return out


def scan_intervals(
    events: Sequence[tuple[str, str]],
    starts: Sequence[str],
    ends: Sequence[str],
    *,
    restart: bool = True,
) -> tuple[list[tuple[str, str]], str | None]:
    out, opened = [], None
    for ts, name in events:
        if name in starts and (opened is None or restart):
            opened = ts
        elif opened is not None and name in ends:
            out.append((opened, ts))
            opened = None
    return out, opened


_LEAD_APPROX = (("dispatched",), ("merged",))
_LEAD_EXACT = (("ready", "ready_observed"), ("done",))


def lead_span(events: Sequence[tuple[str, str]], *, exact: bool) -> tuple[str, str] | None:
    starts, ends = _LEAD_EXACT if exact else _LEAD_APPROX
    return next(iter(scan_intervals(events, starts, ends, restart=False)[0]), None)


def _hours(a: str, b: str) -> float:
    return (parse_ts(b) - parse_ts(a)).total_seconds() / _HOURS


def _grouped(ms: Sequence[_Ms], exact: bool) -> dict[tuple, list[tuple[str, str]]]:
    out: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
    for m in ms:
        if m.exact == exact:
            out[(m.source, m.key)].append((m.ts, m.name))
    return out


def _timing_series(
    db: sqlite3.Connection,
    q: MetricQuery,
    spec: SeriesSpec,
    samples: list[Sample],
    cut: str | None,
) -> Series:
    approx = cut is None or parse_ts(cut) > q.start
    return make_series(db, q, spec, samples, samples, how="median", approx=approx, exact_from=cut)


def lead_time(db: sqlite3.Connection, q: MetricQuery) -> Series:
    cut = exact_cutover(db)
    ms = _load(db, q)
    samples: list[Sample] = []
    for (source, _), evs in _grouped(ms, False).items():
        if span := lead_span(evs, exact=False):
            start, end = span
            if cut is None or end < cut:
                samples.append((end, source, _hours(start, end)))
    for (source, _), evs in _grouped(ms, True).items():
        if span := lead_span(evs, exact=True):
            samples.append((span[1], source, _hours(*span)))
    spec = SeriesSpec(
        "lead_time", "Lead time", "hours", "duration", _LIFECYCLE_KINDS, any_kind=True
    )
    return _timing_series(db, q, spec, samples, cut)


def stage_time(db: sqlite3.Connection, q: MetricQuery, stage: str) -> Series:
    if stage not in APPROX_STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    cut = exact_cutover(db)
    ms = _load(db, q)
    samples: list[Sample] = []
    starts = APPROX_STAGES[stage]
    ends = tuple({m.name for m in ms if not m.exact} - set(starts) - {"ready_observed"})
    for (source, _), evs in _grouped(ms, False).items():
        spans, _ = scan_intervals(evs, starts, ends)
        if spans and (cut is None or spans[-1][1] < cut):
            samples.append((spans[-1][1], source, sum(_hours(a, b) for a, b in spans)))
    exact_names = {m.name for m in ms if m.exact} - {stage, "ready_observed"}
    for (source, _), evs in _grouped(ms, True).items():
        spans, _ = scan_intervals(evs, (stage,), tuple(exact_names), restart=False)
        if spans:
            samples.append((spans[-1][1], source, sum(_hours(a, b) for a, b in spans)))
    spec = SeriesSpec(
        f"stage_time.{stage}", f"Stage time: {STAGE_NAMES.get(stage, stage)}", "hours", "duration", _LIFECYCLE_KINDS,
        any_kind=True,
    )  # fmt: skip
    return _timing_series(db, q, spec, samples, cut)


MERGE_KINDS = (
    "merge_succeeded",
    "dispatch_merged_pr_references_closed",
    "finalize_externally_merged",
    "reconcile",
    "lifecycle_transition",
)


_MERGE_MILESTONES = (_LEAD_APPROX[1][0], _LEAD_EXACT[1][0])


def pr_links_last_row(db: sqlite3.Connection, end_iso: str) -> dict[tuple[str, int], int]:
    return {
        (s, pr): i
        for s, i, pr in db.execute(
            "SELECT source, issue, pr FROM issue_milestones"
            " WHERE issue IS NOT NULL AND pr IS NOT NULL AND ts < ?",
            (end_iso,),
        )
    }


def pr_links_max_issue(db: sqlite3.Connection, source: str) -> dict[tuple[str, int], int]:
    return {
        (s, pr): i
        for s, pr, i in db.execute(
            "SELECT source, pr, MAX(issue) FROM issue_milestones"
            " WHERE source = ? AND issue IS NOT NULL AND pr IS NOT NULL GROUP BY source, pr",
            (source,),
        )
    }


def first_merges(
    db: sqlite3.Connection,
    link: Mapping[tuple[str, int], int],
    *,
    end_iso: str | None = None,
    source: str | None = None,
) -> list[tuple[str, str, int | None, int | None, str]]:
    where, args = "", list(_MERGE_MILESTONES)
    if end_iso is not None:
        where += " AND ts < ?"
        args.append(end_iso)
    if source is not None:
        where += " AND source = ?"
        args.append(source)
    rows = db.execute(
        "SELECT ts, source, issue, pr, event_kind FROM issue_milestones"
        f" WHERE milestone IN (?, ?){where} ORDER BY ts, src_id, seq",
        args,
    ).fetchall()
    seen: set = set()
    firsts = []
    for ts, src, issue, pr, kind in rows:
        linked = issue if issue is not None else link.get((src, pr))
        key = (src, linked) if linked is not None else (src, "pr", pr)
        if key not in seen:
            seen.add(key)
            firsts.append((ts, src, issue, pr, kind))
    return firsts


def merges_per_day(db: sqlite3.Connection, q: MetricQuery) -> Series:
    firsts = [
        (ts, source, kind)
        for ts, source, _, _, kind in first_merges(
            db, pr_links_last_row(db, q.end_iso), end_iso=q.end_iso
        )
    ]
    firsts = drop_reconcile_backfill(firsts)
    samples: list[Sample] = [(ts, source, 1.0) for ts, source, _ in firsts]
    approx = any(kind == "reconcile" for _, _, kind in firsts)
    spec = SeriesSpec("merges_per_day", "Merges", "merges", "count", MERGE_KINDS, any_kind=True)
    return make_series(db, q, spec, samples, samples, how="sum", approx=approx)


BACKFILL_BURST = 20


def drop_reconcile_backfill(
    firsts: Sequence[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    burst: dict[tuple[str, str], int] = defaultdict(int)
    for ts, source, kind in firsts:
        if kind == "reconcile":
            burst[(source, ts[:13])] += 1
    return [
        f
        for f in firsts
        if not (f[2] == "reconcile" and burst[(f[1], f[0][:13])] >= BACKFILL_BURST)
    ]


def pass_gauge(
    db: sqlite3.Connection, q: MetricQuery, spec: SeriesSpec, col: str, fleet_col: str | None
) -> Series:
    cols = f"ts, source, {col}" + (f", {fleet_col}" if fleet_col else "")
    rows = db.execute(
        f"SELECT {cols} FROM pass_samples WHERE ts >= ? AND ts < ? AND source NOT IN (?, ?)",
        (q.start_iso, q.end_iso, *_NON_REPO_SOURCES),
    ).fetchall()
    per_repo = [(r[0], r[1], float(r[2])) for r in rows if r[2] is not None]
    combined = [(r[0], r[1], float(r[3])) for r in rows if fleet_col and r[3] is not None]
    return make_series(db, q, spec, combined or per_repo, per_repo, how="mean")


def work_in_progress(db: sqlite3.Connection, q: MetricQuery) -> Series:
    spec = SeriesSpec(
        "wip", "Work in progress", "workers", "gauge", ("dispatch",), check_instrumented=True
    )
    return pass_gauge(db, q, spec, "live_sessions", "fleet_live_sessions")


def queue_depth(db: sqlite3.Connection, q: MetricQuery) -> Series:
    spec = SeriesSpec(
        "queue_depth", "Queue depth", "issues", "gauge", ("dispatch",),
        check_instrumented=True, combine="repo_sum",
    )  # fmt: skip
    return pass_gauge(db, q, spec, "dispatchable", None)
