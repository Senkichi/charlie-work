from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path

from ..atomic_write import write_json_atomic
from ..state import StateLockBusy, advisory_file_lock, utc_now

logger = logging.getLogger(__name__)


def load_reported(path: Path) -> frozenset[int]:
    if not path.exists():
        return frozenset()
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, LookupError, ValueError):
        logger.warning(
            "unresolved-issue baseline %s unreadable; treating as empty (every "
            "currently-unresolved number reports once more)",
            path,
        )
        return frozenset()
    numbers = data.get("unresolved") if isinstance(data, dict) else None
    if not isinstance(numbers, list):
        return frozenset()
    return frozenset(n for n in numbers if isinstance(n, int) and not isinstance(n, bool))


def settle_reported(
    path: Path, *, resolved: Iterable[int], unresolved: Iterable[int]
) -> frozenset[int] | None:
    resolved_set = frozenset(resolved)
    unresolved_set = frozenset(unresolved)

    def advance(current: frozenset[int]) -> frozenset[int]:
        return (current - resolved_set) | unresolved_set

    try:
        current = load_reported(path)
        if advance(current) == current:
            return frozenset()
        path.parent.mkdir(parents=True, exist_ok=True)
        with advisory_file_lock(path):
            current = load_reported(path)
            updated = advance(current)
            if updated != current:
                write_json_atomic(
                    path,
                    {"version": 1, "generated_at": utc_now(), "unresolved": sorted(updated)},
                )
            return unresolved_set - current
    except (StateLockBusy, OSError) as exc:
        logger.warning(
            "unresolved-issue baseline write failed at %s; using the instance-local "
            "baseline for this observation (%s)",
            path,
            exc,
        )
        return None


__all__ = ["load_reported", "settle_reported"]
