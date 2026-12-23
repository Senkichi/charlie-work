from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

logger = logging.getLogger(__name__)

DISAGREEMENT_KIND = "markdown_guard_disagreement"

GUARD_VERDICT = "verdict"
GUARD_RESCUE_VERDICT = "rescue_verdict"
GUARD_OUTBOUND_MASK = "outbound_mask"

NO_VERDICT = "none"

_SEVERITY: dict[str, int] = {"approved": 0, NO_VERDICT: 1, "request_changes": 2, "blocked": 3}
_UNKNOWN_SEVERITY = max(_SEVERITY.values()) + 1

_T = TypeVar("_T")

Ranges = Sequence[tuple[int, int]]


@dataclass(frozen=True)
class Disagreement:
    guard: str
    legacy: str
    new: str
    chosen: str


DisagreementCallback = Callable[[Disagreement], None]


@dataclass(frozen=True)
class Sink:
    state_path: Path
    repo: str | None = None


_sink: ContextVar[Sink | None] = ContextVar("markdown_guard_sink", default=None)


def bind_sink(state_path: Path, repo: str | None = None) -> Token[Sink | None] | None:
    if not isinstance(state_path, Path):
        return None
    return _sink.set(Sink(state_path, repo))


def unbind_sink(token: Token[Sink | None] | None) -> None:
    if token is not None:
        _sink.reset(token)


def bind_state_path(state_path: Path | None, repo: str | None = None) -> None:
    _sink.set(None if state_path is None else Sink(state_path, repo))


def sink_callback(state_path: Path, repo: str | None = None) -> DisagreementCallback:
    def _emit(disagreement: Disagreement) -> None:
        emit_disagreement(disagreement, state_path=state_path, repo=repo)

    return _emit


def emit_disagreement(
    disagreement: Disagreement,
    *,
    state_path: Path | None = None,
    repo: str | None = None,
) -> None:
    logger.warning(
        "%s: guard=%s legacy=%s new=%s chosen=%s",
        DISAGREEMENT_KIND,
        disagreement.guard,
        disagreement.legacy,
        disagreement.new,
        disagreement.chosen,
    )
    if state_path is None:
        ambient = _sink.get()
        if ambient is None:
            return
        state_path, repo = ambient.state_path, repo or ambient.repo
    try:
        from .instrumentation import log_event

        # write-gate-exempt(issue=1505): pure-guard observability; log_event is best-effort and never raises, no WriteGate is in scope here.
        log_event(  # event-consumer: audit-only -- read by the operator's soak query (events.db kind=markdown_guard_disagreement) that decides when the legacy paths are deleted; no in-repo consumer by design
            state_path,
            DISAGREEMENT_KIND,
            {
                "guard": disagreement.guard,
                "legacy": disagreement.legacy,
                "new": disagreement.new,
                "chosen": disagreement.chosen,
                "repo": repo,
            },
            repo=repo,
        )
    except Exception:  # noqa: BLE001 -- telemetry must not alter a guard's result
        logger.warning("%s emission failed", DISAGREEMENT_KIND, exc_info=True)


def _report(disagreement: Disagreement, on_disagreement: DisagreementCallback | None) -> None:
    try:
        (on_disagreement or emit_disagreement)(disagreement)
    except Exception:  # noqa: BLE001 -- a broken callback must not alter a guard's result
        logger.warning("%s callback failed", DISAGREEMENT_KIND, exc_info=True)


def decision_severity(decision: str) -> int:
    return _SEVERITY.get(decision, _UNKNOWN_SEVERITY)


def choose_more_severe(
    legacy: _T | None,
    new: _T | None,
    *,
    guard: str,
    decision_of: Callable[[_T], str],
    on_disagreement: DisagreementCallback | None = None,
) -> _T | None:
    legacy_label = NO_VERDICT if legacy is None else decision_of(legacy)
    new_label = NO_VERDICT if new is None else decision_of(new)
    if legacy_label == new_label:
        return legacy
    if decision_severity(new_label) > decision_severity(legacy_label):
        chosen, chosen_label = new, new_label
    else:
        chosen, chosen_label = legacy, legacy_label
    _report(Disagreement(guard, legacy_label, new_label, chosen_label), on_disagreement)
    return chosen


def intersect_ranges(
    legacy: Ranges,
    new: Ranges,
    *,
    guard: str = GUARD_OUTBOUND_MASK,
    on_disagreement: DisagreementCallback | None = None,
) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    i = j = 0
    while i < len(legacy) and j < len(new):
        start = max(legacy[i][0], new[j][0])
        end = min(legacy[i][1], new[j][1])
        if start < end:
            out.append((start, end))
        if legacy[i][1] < new[j][1]:
            i += 1
        else:
            j += 1
    if list(legacy) != list(new):
        _report(
            Disagreement(guard, _render(legacy), _render(new), _render(out)),
            on_disagreement,
        )
    return out


def _render(ranges: Ranges, limit: int = 20) -> str:
    shown = ",".join(f"{start}-{end}" for start, end in ranges[:limit])
    extra = len(ranges) - limit
    return shown + (f",+{extra}" if extra > 0 else "") if ranges else "-"
