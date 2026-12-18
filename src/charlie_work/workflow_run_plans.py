"""Pure workflow-run planning decisions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SupersededPlan:
    total_queued: int
    keep: dict[str, Any] | None
    cancel: tuple[dict[str, Any], ...]


def plan_superseded_cancels(rows: list[dict[str, Any]]) -> SupersededPlan:
    queued = [row for row in rows if row.get("status") == "queued"]
    queued.sort(key=lambda row: row.get("createdAt", ""), reverse=True)
    if not queued:
        return SupersededPlan(0, None, ())
    return SupersededPlan(len(queued), queued[0], tuple(queued[1:]))
