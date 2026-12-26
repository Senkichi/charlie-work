from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_RESETS_IN_PATTERN = re.compile(
    r"resets? in\s+(?:(\d+)\s*(?:hours?|hrs?)\b)?[\s,]*(?:and\s+)?(?:(\d+)\s*(?:minutes?|mins?)\b)?",
    re.IGNORECASE,
)

_RESETS_CLOCK_PATTERN = re.compile(
    r"resets?\s+(\d{1,2}):(\d{2})\s*(am|pm)\s*\(([^)]+)\)",
    re.IGNORECASE,
)

_RESOURCE_EXHAUSTED_PATTERN = re.compile(
    r'"cognition\.ai/errorKind"\s*:\s*"resource_exhausted"',
    re.IGNORECASE,
)

_PROVIDER_AUTH_PATTERN = re.compile(
    r"\b401\b|\b403\b|authentication(?:\s+failed)?|unauthorized|"
    r"invalid[-\s]?api[-\s]?key|invalid[-\s]?authentication|"
    r"permission_denied|auth(?:entication)?\s+error",
    re.IGNORECASE,
)

HARNESS_AUTH_FAILED_KIND = "harness_auth_failed"

PROVIDER_THROTTLE_FAILURE_KINDS: frozenset[str] = frozenset(
    {
        "quota_exhausted",
        "rate_limited",
        "provider_auth",
        HARNESS_AUTH_FAILED_KIND,
        "cloud_unavailable",
    }
)


def is_provider_throttle_failure(failure_kind: str | None) -> bool:
    return failure_kind in PROVIDER_THROTTLE_FAILURE_KINDS


def _parse_reset_in_minutes(tail: str) -> int | None:
    for match in _RESETS_IN_PATTERN.finditer(tail):
        hours, minutes = match.group(1), match.group(2)
        if hours is None and minutes is None:
            continue
        return int(hours or 0) * 60 + int(minutes or 0)
    return None


def is_provider_auth_failure(tail: str) -> bool:
    return _PROVIDER_AUTH_PATTERN.search(tail) is not None


_DEVIN_NOT_LOGGED_IN = re.compile(r"Not logged in\b", re.IGNORECASE)
_DEVIN_INVALID_API_KEY = re.compile(r"Authentication required:\s*invalid api key\b", re.IGNORECASE)
_DEVIN_UNKNOWN_MODEL = re.compile(r"Unknown model:\s*'[^'\n]*'\s*$", re.IGNORECASE)
_DEVIN_AVAILABLE_HEADER = re.compile(r"Available:\s*$", re.IGNORECASE)
_HARNESS_AUTH_EVIDENCE_MAX_CHARS = 300


def is_claude_synthetic_auth_assistant(event: Mapping[str, object]) -> bool:
    if event.get("type") != "assistant":
        return False
    message = event.get("message")
    if not isinstance(message, Mapping):
        return False
    if message.get("model") != "<synthetic>":
        return False
    error = message.get("error", event.get("error"))
    if error == "authentication_failed":
        return True
    return isinstance(error, Mapping) and error.get("type") == "authentication_failed"


def claude_harness_auth_evidence(text: str) -> str | None:
    assistant_lines: list[str] = []
    result_is_single_error_turn = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant":
            if is_claude_synthetic_auth_assistant(event):
                assistant_lines.append(stripped)
            else:
                assistant_lines.append("")
        elif event.get("type") == "result" and event.get("is_error") is True:
            result_is_single_error_turn = event.get("num_turns") == 1

    if len(assistant_lines) == 1 and assistant_lines[0] and result_is_single_error_turn:
        return assistant_lines[0][:_HARNESS_AUTH_EVIDENCE_MAX_CHARS]
    return None


def devin_harness_auth_evidence(text: str) -> str | None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("Error:"):
            continue
        body = line[len("Error:") :].strip()
        if _DEVIN_NOT_LOGGED_IN.match(body) or _DEVIN_INVALID_API_KEY.search(body):
            return line.strip()[:_HARNESS_AUTH_EVIDENCE_MAX_CHARS]
        if _DEVIN_UNKNOWN_MODEL.match(body):
            rest = lines[index + 1 :]
            if (
                rest
                and _DEVIN_AVAILABLE_HEADER.match(rest[0].strip())
                and not any(tail_line.strip() for tail_line in rest[1:])
            ):
                return f"{line.strip()} | Available: (empty)"[:_HARNESS_AUTH_EVIDENCE_MAX_CHARS]
    return None


PERMISSION_DENIED_FAILURE_KIND = "permission_denied"
_HEADLESS_PERMISSION_DENIAL_PATTERN = re.compile(
    r"approve\s+(?:the\s+)?(?:command|bash|tool)\s+execution|"
    r"requires?\s+(?:your\s+)?approval|"
    r"(?:command|tool)\s+(?:was|were)\s+(?:denied|not\s+allowed)|"
    r"permission\s+to\s+run\s+(?:this|these|the)\s+(?:command|bash)",
    re.IGNORECASE,
)


def is_headless_permission_denial(text: str) -> bool:
    return bool(_HEADLESS_PERMISSION_DENIAL_PATTERN.search(text))


def match_throttle_tail(tail: str, markers: Sequence[str]) -> tuple[bool, int | None]:
    tail_lower = tail.lower()
    matched = any(marker.lower() in tail_lower for marker in markers)
    if not matched:
        return False, None
    return True, _parse_reset_in_minutes(tail)


def match_quota_tail(tail: str, markers: Sequence[str]) -> bool:
    if _RESOURCE_EXHAUSTED_PATTERN.search(tail):
        return True
    tail_lower = tail.lower()
    return any(marker.lower() in tail_lower for marker in markers)


def parse_reset_clock_time(tail: str, now: datetime) -> datetime | None:
    match = _RESETS_CLOCK_PATTERN.search(tail)
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    meridiem = match.group(3).lower()
    zone_name = match.group(4).strip()

    if meridiem == "am":
        if hour == 12:
            hour = 0
    else:
        if hour != 12:
            hour += 12

    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return None

    now_in_zone = now.astimezone(zone)
    candidate = now_in_zone.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_in_zone:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


__all__ = [
    "HARNESS_AUTH_FAILED_KIND",
    "PROVIDER_THROTTLE_FAILURE_KINDS",
    "claude_harness_auth_evidence",
    "devin_harness_auth_evidence",
    "is_claude_synthetic_auth_assistant",
    "is_provider_auth_failure",
    "is_provider_throttle_failure",
    "match_quota_tail",
    "match_throttle_tail",
    "parse_reset_clock_time",
]
