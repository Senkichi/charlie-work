from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import OrchestratorConfig
from .throttle_signatures import (
    HARNESS_AUTH_FAILED_KIND,
    PERMISSION_DENIED_FAILURE_KIND,
    is_claude_synthetic_auth_assistant,
    is_headless_permission_denial,
    is_provider_auth_failure,
    match_quota_tail,
    match_throttle_tail,
)

_CLASSIFY_DEFAULT_THROTTLE_ERROR_MARKERS = OrchestratorConfig().runtime.throttle_error_markers
_CLASSIFY_DEFAULT_QUOTA_ERROR_MARKERS = OrchestratorConfig().runtime.quota_error_markers
_DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES = 15
_DEFAULT_QUOTA_COOLDOWN_HOURS = 24

CLOUD_UNAVAILABLE_COOLDOWN = timedelta(minutes=30)
CLOUD_UNAVAILABLE_MARKER = "CLOUD_UNAVAILABLE"
_CLOUD_UNAVAILABLE_LINE = re.compile(rf"^{CLOUD_UNAVAILABLE_MARKER}:", re.MULTILINE)
CLOUD_WATCHER_BANNER = "CLOUD_WATCHER_START"
_CLOUD_WATCHER_BANNER_LINE = re.compile(rf"^{CLOUD_WATCHER_BANNER}\s*$", re.MULTILINE)

_PROVIDER_SUSPENDED_PHRASE = re.compile(
    r"insufficient\s+(?:balance|funds|credit)"
    r"|account\s+(?:is\s+)?suspended"
    r"|suspended\s+due\s+to\s+(?:insufficient\s+balance|billing|payment|unpaid)"
    r"|recharge\s+your\s+account"
    r"|please\s+recharge",
    re.IGNORECASE,
)
_PROVIDER_SUSPENDED_ANCHOR = re.compile(
    r"^\s*(?:api\s+)?error\s*:|\b402\b",
    re.IGNORECASE,
)


def _provider_suspension_in_tail(tail: str) -> bool:
    for line in tail.splitlines():
        if _PROVIDER_SUSPENDED_PHRASE.search(line) and _PROVIDER_SUSPENDED_ANCHOR.search(line):
            return True
    return False


_TAIL_LINE_TS_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})"
)


def _tail_emission_timestamp(tail: str) -> datetime | None:
    for line in reversed(tail.splitlines()):
        if line.lstrip().startswith("{"):
            continue
        match = _TAIL_LINE_TS_PATTERN.search(line)
        if match is None:
            continue
        try:
            return datetime.fromisoformat(match.group(0))
        except ValueError:
            continue
    return None


def _parse_event(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if isinstance(event, dict) and isinstance(event.get("type"), str):
        return event
    return None


def _is_stream_json(tail: str) -> bool:
    return any(_parse_event(line) is not None for line in tail.splitlines())


_CLI_ERROR_EVENT_TYPES = frozenset({"system", "rate_limit_event"})


def _event_is_cli_error_output(event: dict) -> bool:
    if event.get("type") == "result" and bool(event.get("is_error")):
        return True
    if is_claude_synthetic_auth_assistant(event):
        return True
    return event.get("type") in _CLI_ERROR_EVENT_TYPES


_STREAM_JSON_SHAPE_PROBE_CHARS = 64 * 1024


def log_is_stream_json(log_text: str) -> bool:
    return _is_stream_json(log_text[:_STREAM_JSON_SHAPE_PROBE_CHARS])


def signature_match_text(
    tail: str, *, cut: bool = False, stream_json: bool | None = None, permission: bool = False
) -> str:
    if stream_json is None:
        stream_json = _is_stream_json(tail)
    if not stream_json:
        return tail
    lines = tail.splitlines()
    if cut and lines:
        lines = lines[1:]
    return "\n".join(
        line
        for line in lines
        if (event := _parse_event(line)) is None
        or _event_is_matchable(event, permission=permission)
    )


def _event_is_matchable(event: dict, *, permission: bool) -> bool:
    if permission and event.get("type") in ("result", "assistant"):
        return True
    return _event_is_cli_error_output(event)


def _event_timestamp(event: dict) -> datetime | None:
    raw = event.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _stream_json_emission_anchor(
    log_path: Path, tail: str, throttle_markers: Sequence[str]
) -> datetime | None:
    lines = tail.splitlines()
    last_event_index = max(
        (i for i, line in enumerate(lines) if _parse_event(line) is not None), default=-1
    )
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        matched, _ = match_throttle_tail(line, throttle_markers)
        if not matched:
            continue
        event = _parse_event(line)
        if event is None:
            return None
        stamped = _event_timestamp(event)
        if stamped is not None:
            return stamped
        if event.get("type") == "result" and index == last_event_index:
            try:
                return datetime.fromtimestamp(log_path.stat().st_mtime, tz=UTC)
            except OSError:
                return None
        return None
    return None


def _throttle_emission_anchor(
    log_path: Path,
    tail: str,
    *,
    now: datetime,
    throttle_markers: Sequence[str],
) -> datetime:
    if _is_stream_json(tail):
        anchor = _stream_json_emission_anchor(log_path, tail, throttle_markers)
        return min(anchor if anchor is not None else now, now)
    anchor = _tail_emission_timestamp(tail)
    if anchor is None:
        try:
            anchor = datetime.fromtimestamp(log_path.stat().st_mtime, tz=UTC)
        except OSError:
            anchor = now
    return min(anchor, now)


def harness_auth_evidence_from_log(
    log_path: Path,
    harness_auth_evidence: Callable[[str], str | None],
    *,
    log_digest: Callable[[str], str] | None = None,
) -> str | None:
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if log_digest is not None:
        log_text = log_digest(log_text)
    tail = log_text[-2048:] if len(log_text) > 2048 else log_text
    match_tail = signature_match_text(
        tail, cut=len(log_text) > len(tail), stream_json=log_is_stream_json(log_text)
    )
    return harness_auth_evidence(match_tail)


def classify_failure(
    log_path: Path,
    throttle_error_markers: Sequence[str] | None = None,
    *,
    quota_error_markers: Sequence[str] | None = None,
    resume_margin_seconds: int = 0,
    account_error_detection: bool = False,
    headless_permission_detection: bool = False,
    cloud_marker_detection: bool = False,
    now: datetime | None = None,
    log_digest: Callable[[str], str] | None = None,
    quota_reset: Callable[[str], timedelta | None] | None = None,
    harness_auth_evidence: Callable[[str], str | None] | None = None,
) -> tuple[str | None, str | None]:
    if not log_path.exists():
        return None, None

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    if log_digest is not None:
        log_text = log_digest(log_text)

    resolved_now = now if now is not None else datetime.now(UTC)
    tail = log_text[-2048:] if len(log_text) > 2048 else log_text
    whole_lines = tail.partition("\n")[2]
    tail_is_cut = len(log_text) > len(tail)
    stream_json = log_is_stream_json(log_text)
    match_tail = signature_match_text(tail, cut=tail_is_cut, stream_json=stream_json)
    permission_match_tail = (
        signature_match_text(tail, cut=tail_is_cut, stream_json=stream_json, permission=True)
        if headless_permission_detection
        else None
    )

    if account_error_detection and _provider_suspension_in_tail(match_tail):
        return "provider_suspended", None

    if account_error_detection and is_provider_auth_failure(match_tail):
        cooldown = timedelta(hours=_DEFAULT_QUOTA_COOLDOWN_HOURS, seconds=resume_margin_seconds)
        throttled_until = resolved_now + cooldown
        return "provider_auth", throttled_until.replace(microsecond=0).isoformat().replace(
            "+00:00", "Z"
        )

    if harness_auth_evidence is not None and harness_auth_evidence(match_tail) is not None:
        return HARNESS_AUTH_FAILED_KIND, None

    quota_markers = (
        quota_error_markers
        if quota_error_markers is not None
        else _CLASSIFY_DEFAULT_QUOTA_ERROR_MARKERS
    )
    if match_quota_tail(match_tail, quota_markers):
        reset = quota_reset(match_tail) if quota_reset is not None else None
        if reset is None:
            reset = timedelta(hours=_DEFAULT_QUOTA_COOLDOWN_HOURS)
        cooldown = reset + timedelta(seconds=resume_margin_seconds)
        throttled_until = resolved_now + cooldown
        return "quota_exhausted", throttled_until.replace(microsecond=0).isoformat().replace(
            "+00:00", "Z"
        )

    markers = (
        throttle_error_markers
        if throttle_error_markers is not None
        else _CLASSIFY_DEFAULT_THROTTLE_ERROR_MARKERS
    )
    matched, reset_minutes = match_throttle_tail(match_tail, markers)
    if matched:
        cooldown = timedelta(
            minutes=reset_minutes
            if reset_minutes is not None
            else _DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES,
            seconds=resume_margin_seconds,
        )
        if reset_minutes is None:
            throttled_until = resolved_now + cooldown
        else:
            whole_lines = whole_lines if len(log_text) > len(tail) else tail
            emitted_at = _throttle_emission_anchor(
                log_path, whole_lines, now=resolved_now, throttle_markers=markers
            )
            throttled_until = max(resolved_now, emitted_at + cooldown)
        return "rate_limited", throttled_until.replace(microsecond=0).isoformat().replace(
            "+00:00", "Z"
        )

    if cloud_marker_detection and (
        _CLOUD_UNAVAILABLE_LINE.search(
            match_tail.partition("\n")[2] if tail_is_cut and not stream_json else match_tail
        )
        or not _CLOUD_WATCHER_BANNER_LINE.search(log_text)
    ):
        return "cloud_unavailable", (resolved_now + CLOUD_UNAVAILABLE_COOLDOWN).replace(
            microsecond=0
        ).isoformat().replace("+00:00", "Z")

    if (
        headless_permission_detection
        and permission_match_tail is not None
        and is_headless_permission_denial(permission_match_tail)
    ):
        return PERMISSION_DENIED_FAILURE_KIND, None

    return None, None
