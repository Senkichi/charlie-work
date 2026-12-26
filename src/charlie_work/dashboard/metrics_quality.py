from __future__ import annotations

import sqlite3
from dataclasses import replace

from .metrics_base import (
    MetricQuery,
    Sample,
    Series,
    SeriesSpec,
    category_series,
    make_ratio_series,
    make_series,
)

_WINDOW = "ts >= ? AND ts < ?"
MAX_ESCALATION_CATEGORIES = 8


def _rows(db: sqlite3.Connection, sql: str, q: MetricQuery, *extra) -> list[tuple]:
    return db.execute(sql, (q.start_iso, q.end_iso, *extra)).fetchall()


def _ones(rows: list[tuple]) -> list[Sample]:
    return [(ts, repo, 1.0) for ts, repo, *_ in rows]


def verdict_mix(db: sqlite3.Connection, q: MetricQuery) -> tuple[Series, ...]:
    rows = _rows(
        db,
        "SELECT ts, source, substr(milestone, 9) FROM issue_milestones"
        f" WHERE milestone LIKE 'verdict\\_%' ESCAPE '\\' AND {_WINDOW}",
        q,
    )
    spec = SeriesSpec("verdict_mix", "Review verdicts", "verdicts", "count", ("record_review",))
    return category_series(db, q, spec, rows, ("approved", "request_changes", "blocked"))


def rework_rate(db: sqlite3.Connection, q: MetricQuery) -> Series:
    rows = _rows(
        db,
        "SELECT ts, source, milestone FROM issue_milestones"
        f" WHERE milestone IN ('dispatched', 'rework_dispatched') AND {_WINDOW}",
        q,
    )
    num = [(ts, repo, 1.0) for ts, repo, m in rows if m == "rework_dispatched"]
    spec = SeriesSpec(
        "rework_rate", "Rework rate", "ratio", "ratio", ("dispatch", "dispatch_rework")
    )
    return make_ratio_series(db, q, spec, num, _ones(rows))


def escalations(db: sqlite3.Connection, q: MetricQuery) -> tuple[Series, ...]:
    rows = _rows(
        db,
        "SELECT ts, source, COALESCE(reason, 'unknown') FROM escalations"
        f" WHERE event_kind != 'unescalate' AND {_WINDOW}",
        q,
    )
    spec = SeriesSpec(
        "escalations", "Escalations", "escalations", "count",
        ("session_failed_escalated", "review_dispatch_escalated", "record_review"),
        any_kind=True,
    )  # fmt: skip
    return category_series(db, q, spec, rows, top=MAX_ESCALATION_CATEGORIES)


def worker_fate(db: sqlite3.Connection, q: MetricQuery) -> tuple[Series, ...]:
    exits = _rows(
        db,
        f"SELECT ts, source, COALESCE(failure_kind, 'unclassified') FROM worker_exits WHERE {_WINDOW}",
        q,
    )
    prs = _rows(
        db,
        "SELECT ts, source, CASE event_kind WHEN 'worker_handoff_pr_opened' THEN 'handoff_pr'"
        " ELSE 'orphan_pr' END FROM issue_milestones WHERE event_kind IN"
        f" ('worker_handoff_pr_opened', 'orphaned_worker_opened_pr') AND {_WINDOW}",
        q,
    )
    spec = SeriesSpec(
        "worker_fate", "Worker fate", "workers", "count",
        ("session_exited", "worker_handoff_pr_opened", "orphaned_worker_opened_pr"),
        any_kind=True,
    )  # fmt: skip
    return category_series(db, q, spec, exits + prs)


def salvage_share(db: sqlite3.Connection, q: MetricQuery) -> Series:
    rows = _rows(
        db,
        "SELECT ts, source, event_kind FROM issue_milestones WHERE event_kind IN"
        f" ('worker_handoff_pr_opened', 'orphaned_worker_opened_pr') AND {_WINDOW}",
        q,
    )
    num = [(ts, repo, 1.0) for ts, repo, k in rows if k == "orphaned_worker_opened_pr"]
    spec = SeriesSpec(
        "salvage_share", "Salvage share", "ratio", "ratio",
        ("worker_handoff_pr_opened", "orphaned_worker_opened_pr"),
    )  # fmt: skip
    return make_ratio_series(db, q, spec, num, _ones(rows))


def verdicts_missed(db: sqlite3.Connection, q: MetricQuery) -> tuple[Series, ...]:
    rows = _rows(
        db,
        "SELECT ts, source, COALESCE(reason_group, 'unknown'),"
        " COALESCE(cause, reason_group, 'unknown'), pr FROM verdict_missed"
        f" WHERE {_WINDOW}",
        q,
    )
    spec = SeriesSpec(
        "verdicts_missed",
        "Review verdicts missed",
        "verdicts",
        "count",
        ("review_verdict_missed",),
    )
    total, *reasons = category_series(
        db, q, spec, [(ts, repo, group) for ts, repo, group, _c, _p in rows]
    )
    pr_samples = [(ts, repo, float(pr)) for ts, repo, _g, _c, pr in rows if pr is not None]
    prs = make_series(
        db,
        q,
        replace(
            spec, name=f"{spec.name}.prs", label="PRs with missed verdicts", combine="repo_sum"
        ),  # fmt: skip
        pr_samples,
        pr_samples,
        how="nunique",
    )
    prs = replace(prs, n=len({(repo, pr) for _t, repo, _g, _c, pr in rows if pr is not None}))
    cause_rows = [(ts, repo, c) for ts, repo, _g, c, _p in rows]
    causes = [
        make_series(
            db,
            q,
            replace(spec, name=f"{spec.name}.cause.{cat}", label=f"{spec.label}: {cat}"),
            part := [(ts, repo, 1.0) for ts, repo, c in cause_rows if c == cat],
            part,
            how="sum",
        )
        for cat in sorted({c for _t, _r, c in cause_rows})
    ]
    return (total, prs, *reasons, *causes)
