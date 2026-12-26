from __future__ import annotations

import math

CONFIDENCE_Z = 1.96


def wilson_interval(k: int, n: int, z: float = CONFIDENCE_Z) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def rate_difference_interval(
    k1: int, n1: int, k2: int, n2: int, z: float = CONFIDENCE_Z
) -> tuple[float, float] | None:
    if n1 <= 0 or n2 <= 0:
        return None
    w1 = wilson_interval(k1, n1, z)
    w2 = wilson_interval(k2, n2, z)
    assert w1 is not None and w2 is not None
    p1, p2 = k1 / n1, k2 / n2
    diff = p1 - p2
    lo = diff - math.sqrt((p1 - w1[0]) ** 2 + (w2[1] - p2) ** 2)
    hi = diff + math.sqrt((w1[1] - p1) ** 2 + (p2 - w2[0]) ** 2)
    return (max(-1.0, lo), min(1.0, hi))
