from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import OrchestratorConfig
from .throttle_signatures import match_throttle_tail

_DEFAULT_THROTTLE_ERROR_MARKERS = OrchestratorConfig().runtime.throttle_error_markers

_DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES = 15


def get_rate_limit_defer_until(
    log_path: Path,
    slack_minutes: int,
    now: datetime | None = None,
    throttle_error_markers: Sequence[str] | None = None,
    resume_margin_seconds: int = 0,
    log_digest: Callable[[str], str] | None = None,
) -> str | None:
    if now is None:
        now = datetime.now(UTC)

    if not log_path.exists():
        return None

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if log_digest is not None:
        log_text = log_digest(log_text)

    tail = log_text[-2048:] if len(log_text) > 2048 else log_text

    markers = (
        throttle_error_markers
        if throttle_error_markers is not None
        else _DEFAULT_THROTTLE_ERROR_MARKERS
    )
    matched, reset_minutes = match_throttle_tail(tail, markers)
    if not matched:
        return None

    minutes = reset_minutes if reset_minutes is not None else _DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES
    cooldown = timedelta(minutes=minutes + slack_minutes, seconds=resume_margin_seconds)
    if reset_minutes is None:
        defer_until = now + cooldown
    else:
        from .failure_classifier import _throttle_emission_anchor

        emitted_at = _throttle_emission_anchor(log_path, tail, now=now, throttle_markers=markers)
        defer_until = max(now, emitted_at + cooldown)
    return defer_until.replace(microsecond=0).isoformat().replace("+00:00", "Z")
