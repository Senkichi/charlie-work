from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Generic, TypeVar

__all__ = [
    "FOREMAN_STATES",
    "ForemanPassOutcome",
    "Result",
    "display_action_outcome",
    "display_state",
]

T = TypeVar("T")


@dataclass(frozen=True)
class Result(Generic[T]):
    value: T | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class ForemanPassOutcome:
    name: str
    outcome: str
    reason: str | None = None
    turn_id: str | None = None
    detail: str | None = None


FOREMAN_STATES = frozenset({"active", "paused", "degraded", "faulted", "done"})

_DEGRADED_DISPLAY = "CRICKET"
_BREAKER_DISPLAY = "WILD CARD"
_BREAKER_REASON = "breaker"


def display_state(state: str, degraded_reasons: Iterable[str] = ()) -> str:
    if state != "degraded":
        return state
    if _BREAKER_REASON in degraded_reasons:
        return _BREAKER_DISPLAY
    return _DEGRADED_DISPLAY


_REFUSED_ACTION_DISPLAY = "jabroni"


def display_action_outcome(outcome: str) -> str:
    return _REFUSED_ACTION_DISPLAY if outcome == "refused" else outcome
