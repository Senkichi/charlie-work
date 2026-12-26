from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .github import label_names

LEVELS: tuple[str, ...] = ("critical", "high", "normal", "low")
CRITICAL = LEVELS[0]
DEFAULT = "normal"
_RANK = {level: rank for rank, level in enumerate(LEVELS)}


def priority_level(labels: Iterable[str], prefix: str) -> str:
    if not prefix:
        return DEFAULT
    folded = prefix.lower()
    named = (
        label[len(prefix) :].strip().lower()
        for label in labels
        if label.lower().startswith(folded)
    )
    known = [level for level in named if level in _RANK]
    return min(known, key=_RANK.__getitem__, default=DEFAULT)


def is_critical(labels: Iterable[str], prefix: str) -> bool:
    return priority_level(labels, prefix) == CRITICAL


def order_by_priority(issues: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    if not prefix:
        return list(issues)
    return sorted(issues, key=lambda issue: _RANK[priority_level(label_names(issue), prefix)])
