from __future__ import annotations

import math
from typing import Mapping

from charlie_work.attachment_contracts.model import (
    AttachmentPoint,
    Kind,
    KindStats,
    SaturationVerdict,
)

FLOOR = 4


def _nearest_rank_quartile(sorted_values: list[int], quartile: float) -> float:
    n = len(sorted_values)
    rank = max(1, min(n, math.ceil(quartile * n)))
    return float(sorted_values[rank - 1])


def _quartiles(counts: list[int]) -> tuple[float, float]:
    ordered = sorted(counts)
    q1 = _nearest_rank_quartile(ordered, 0.25)
    q3 = _nearest_rank_quartile(ordered, 0.75)
    return q1, q3


def _eligible_points(
    points: tuple[AttachmentPoint, ...], kind: Kind
) -> tuple[AttachmentPoint, ...]:
    same_kind = tuple(p for p in points if p.kind == kind)
    return tuple(
        p
        for p in same_kind
        if not p.is_linear_ledger and not p.is_structurally_trivial and p.member_count >= 1
    )


def saturate(points: tuple[AttachmentPoint, ...], kind: Kind) -> tuple[SaturationVerdict, ...]:
    eligible = _eligible_points(points, kind)
    counts = [p.member_count for p in eligible]
    population = len(counts)

    if population < FLOOR:
        return tuple(
            SaturationVerdict(
                point=p,
                saturated=False,
                q3=0.0,
                iqr=0.0,
                boundary=0.0,
                population=population,
            )
            for p in eligible
        )

    q1, q3 = _quartiles(counts)
    iqr = q3 - q1
    boundary = q3 + 1.5 * iqr

    if iqr == 0.0:
        return tuple(
            SaturationVerdict(
                point=p,
                saturated=False,
                q3=q3,
                iqr=0.0,
                boundary=boundary,
                population=population,
            )
            for p in eligible
        )

    return tuple(
        SaturationVerdict(
            point=p,
            saturated=p.member_count > boundary,
            q3=q3,
            iqr=iqr,
            boundary=boundary,
            population=population,
        )
        for p in eligible
    )


def saturate_with_fence(
    points: tuple[AttachmentPoint, ...], kind: Kind, stats: KindStats
) -> tuple[SaturationVerdict, ...]:
    eligible = _eligible_points(points, kind)

    if stats.population < FLOOR or stats.iqr == 0.0:
        return tuple(
            SaturationVerdict(
                point=p,
                saturated=False,
                q3=stats.q3,
                iqr=stats.iqr,
                boundary=stats.boundary,
                population=stats.population,
            )
            for p in eligible
        )

    return tuple(
        SaturationVerdict(
            point=p,
            saturated=p.member_count > stats.boundary,
            q3=stats.q3,
            iqr=stats.iqr,
            boundary=stats.boundary,
            population=stats.population,
        )
        for p in eligible
    )


def saturate_all(
    points: tuple[AttachmentPoint, ...], kinds: tuple[Kind, ...]
) -> tuple[SaturationVerdict, ...]:
    verdicts: list[SaturationVerdict] = []
    for kind in kinds:
        verdicts.extend(saturate(points, kind))
    return tuple(verdicts)


def saturate_all_with_fences(
    points: tuple[AttachmentPoint, ...], kind_stats: Mapping[Kind, KindStats]
) -> tuple[SaturationVerdict, ...]:
    verdicts: list[SaturationVerdict] = []
    for kind in sorted(kind_stats):
        verdicts.extend(saturate_with_fence(points, kind, kind_stats[kind]))
    return tuple(verdicts)
