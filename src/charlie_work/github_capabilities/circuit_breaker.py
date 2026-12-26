from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Literal

from ..config_validation import AtLeastOne, NonNeg, Typed
from ..github_transport.failure_markers import TRANSPORT_CLASS_MARKERS

__all__ = [
    "GhFailureClass",
    "classify_gh_failure",
    "CircuitBreakerState",
    "GhCircuitBreakerConfig",
]


class GhFailureClass(Enum):
    TRANSPORT = "transport"
    SEMANTIC = "semantic"


_TRANSPORT_CLASS_MARKERS: tuple[str, ...] = TRANSPORT_CLASS_MARKERS

_TRANSPORT_CLASS_RE = re.compile(
    "|".join(re.escape(marker) for marker in _TRANSPORT_CLASS_MARKERS)
)


def classify_gh_failure(error: str | None, *, timed_out: bool = False) -> GhFailureClass:
    if timed_out:
        return GhFailureClass.TRANSPORT
    if not error:
        return GhFailureClass.SEMANTIC
    if _TRANSPORT_CLASS_RE.search(error.lower()):
        return GhFailureClass.TRANSPORT
    return GhFailureClass.SEMANTIC


_Phase = Literal["closed", "open", "half_open"]

BreakerTransition = Literal["opened", "closed"]


class CircuitBreakerState:
    def __init__(
        self,
        *,
        failure_threshold: int,
        cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError(f"failure_threshold must be >= 1, got {failure_threshold}")
        if cooldown_seconds < 0:
            raise ValueError(f"cooldown_seconds must be >= 0, got {cooldown_seconds}")
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._phase: _Phase = "closed"
        self._consecutive_failures = 0
        self._opened_at: float | None = None

    @property
    def phase(self) -> _Phase:
        return self._phase

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def failure_threshold(self) -> int:
        return self._failure_threshold

    @property
    def cooldown_seconds(self) -> float:
        return self._cooldown_seconds

    def allow_call(self) -> bool:
        if self._phase == "closed":
            return True
        if self._phase == "half_open":
            return True
        assert self._opened_at is not None
        if self._clock() - self._opened_at >= self._cooldown_seconds:
            self._phase = "half_open"
            return True
        return False

    def record_success(self) -> BreakerTransition | None:
        was_tripped = self._phase != "closed"
        self._phase = "closed"
        self._consecutive_failures = 0
        self._opened_at = None
        return "closed" if was_tripped else None

    def record_transport_failure(self) -> BreakerTransition | None:
        if self._phase == "half_open":
            self._phase = "open"
            self._opened_at = self._clock()
            return "opened"

        self._consecutive_failures += 1
        if self._phase == "closed" and self._consecutive_failures >= self._failure_threshold:
            self._phase = "open"
            self._opened_at = self._clock()
            return "opened"
        return None

    def reset(self) -> None:
        self._phase = "closed"
        self._consecutive_failures = 0
        self._opened_at = None


@dataclass(frozen=True)
class GhCircuitBreakerConfig:
    failure_threshold: Annotated[int, Typed, AtLeastOne] = 5
    cooldown_seconds: Annotated[float, Typed, NonNeg] = 60.0
