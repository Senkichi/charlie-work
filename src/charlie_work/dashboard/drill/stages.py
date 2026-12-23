from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from ..metrics_flow import APPROX_STAGES, STAGES, lead_span, scan_intervals
from ..timeutil import parse_ts
from .types import StageSpan, StageTime

Milestone = tuple[str, str, bool]


def _secs(a: str, b: str) -> float:
    return max(0.0, (parse_ts(b) - parse_ts(a)).total_seconds())


def stage_spans(milestones: Sequence[Milestone], now: datetime) -> tuple[StageSpan, ...]:
    exact = any(e for _, _, e in milestones)
    evs = [(ts, name) for ts, name, e in milestones if e == exact]
    names = {name for _, name in evs} - {"ready_observed"}
    out: list[StageSpan] = []
    for stage in STAGES:
        starts = (stage,) if exact else APPROX_STAGES[stage]
        spans, opened = scan_intervals(evs, starts, tuple(names - set(starts)), restart=not exact)
        out += [StageSpan(stage, a, b, _secs(a, b), False) for a, b in spans]
        if opened is not None:
            end = now.isoformat()
            out.append(StageSpan(stage, opened, end, _secs(opened, end), True))
    return tuple(out)


def stage_times(
    milestones: Sequence[Milestone], now: datetime
) -> tuple[tuple[StageTime, ...], float | None, bool]:
    exact = any(e for _, _, e in milestones)
    evs = [(ts, name) for ts, name, e in milestones if e == exact]
    spans = stage_spans(milestones, now)
    out: list[StageTime] = []
    for stage in STAGES:
        mine = [s for s in spans if s.stage == stage]
        if mine:
            total = sum(s.seconds for s in mine)
            out.append(StageTime(stage, total, len(mine), any(s.open_now for s in mine)))
    span = lead_span(evs, exact=exact)
    lead = _secs(*span) if span else None
    return tuple(out), lead, not exact
