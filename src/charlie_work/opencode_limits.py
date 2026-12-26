from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from .opencode_log import ZEN_FREE_LIMIT_MARKER
from .opencode_worker import _host_auth_path

log = logging.getLogger(__name__)

GO_PROVIDER = "opencode-go"
GO_API_BASE = "https://opencode.ai/zen/go/v1"
GO_LIMIT_ERROR = "GoUsageLimitError"

CLEARED_COOLDOWN = timedelta(minutes=15)
ZEN_FREE_COOLDOWN = timedelta(hours=1)
_CACHE_SECONDS = 120.0
_TIMEOUT_SECONDS = 10.0

_RESET_IN = re.compile(
    r"reset in ((?:\d+\s*(?:days?|hours?|minutes?|seconds?)[\s,]*(?:and\s+)?)+)"
)
_RESET_PART = re.compile(r"(\d+)\s*(day|hour|minute|second)")
_LIMIT_HOURS = re.compile(r"(\d+)[- ]?hour", re.IGNORECASE)
_LIMIT_WINDOWS = {"day": timedelta(days=1), "week": timedelta(days=7), "month": timedelta(days=30)}
_RETRY_AFTER_MS = re.compile(r"\bretry-after-ms=(\d+)\b")
_RETRY_AFTER_WINDOW_FLOOR = timedelta(minutes=5)

_open = urllib.request.urlopen

_cache_lock = threading.Lock()
_cache: tuple[float, timedelta | None] | None = None


def reset_from_text(text: str) -> timedelta | None:
    matches = list(_RESET_IN.finditer(text))
    if not matches:
        return None
    total = timedelta()
    for amount, unit in _RESET_PART.findall(matches[-1].group(1)):
        total += timedelta(**{f"{unit}s": int(amount)})
    return total or None


def window_for_limit_name(limit_name: str) -> timedelta | None:
    hours = _LIMIT_HOURS.search(limit_name)
    if hours:
        return timedelta(hours=int(hours.group(1)))
    lowered = limit_name.lower()
    for word, window in _LIMIT_WINDOWS.items():
        if word in lowered:
            return window
    return None


def _retry_after(headers: Any) -> timedelta | None:
    raw_ms = headers.get("retry-after-ms")
    if raw_ms:
        try:
            return timedelta(milliseconds=max(0.0, float(raw_ms)))
        except ValueError:
            pass
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return timedelta(seconds=max(0.0, float(raw)))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(timedelta(), moment - datetime.now(UTC))


def reset_from_429(headers: Any, body: str) -> timedelta | None:
    if GO_LIMIT_ERROR not in body:
        return None
    retry = _retry_after(headers)
    if retry is not None:
        return retry
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    limit_name = metadata.get("limitName") if isinstance(metadata, dict) else None
    return window_for_limit_name(limit_name) if isinstance(limit_name, str) else None


def _go_api_key() -> str | None:
    try:
        entries = json.loads(_host_auth_path(os.environ).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = entries.get(GO_PROVIDER) if isinstance(entries, dict) else None
    key = entry.get("key") if isinstance(entry, dict) else None
    return key if isinstance(key, str) and key else None


def _request(
    key: str, method: str, path: str, body: dict[str, Any] | None
) -> tuple[int, Any, str]:
    headers = {
        "Authorization": f"Bearer {key}",
        "content-type": "application/json",
        "user-agent": "charlie-work-quota-probe",
        "x-opencode-session": f"ses_cw_probe_{uuid.uuid4().hex[:16]}",
    }
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"{GO_API_BASE}{path}", data=data, headers=headers, method=method
    )
    try:
        with _open(request, timeout=_TIMEOUT_SECONDS) as response:
            return response.status, response.headers, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode("utf-8", "replace")


def _probe_model(key: str) -> str | None:
    status, _, body = _request(key, "GET", "/models", None)
    if status != 200:
        return None
    payload = json.loads(body)
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                return entry["id"]
    return None


def probe_go_reset() -> timedelta | None:
    key = _go_api_key()
    if key is None:
        return None
    try:
        model = _probe_model(key)
        if model is None:
            return None
        status, headers, body = _request(
            key,
            "POST",
            "/chat/completions",
            {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "."}]},
        )
    except (OSError, ValueError) as exc:
        log.warning("opencode Go quota probe failed: %s", type(exc).__name__)
        return None
    if status == 200:
        return CLEARED_COOLDOWN
    if status == 429:
        return reset_from_429(headers, body)
    log.warning("opencode Go quota probe: unexpected HTTP %s", status)
    return None


def go_quota_reset(tail: str) -> timedelta | None:
    stated = reset_from_text(tail)
    if stated is None:
        ms = _RETRY_AFTER_MS.search(tail)
        if ms:
            try:
                delta = timedelta(milliseconds=int(ms.group(1)))
            except (ValueError, OverflowError):
                delta = None
            if delta is not None and delta >= _RETRY_AFTER_WINDOW_FLOOR:
                stated = delta
    if stated is not None:
        return stated
    if ZEN_FREE_LIMIT_MARKER in tail:
        return ZEN_FREE_COOLDOWN
    if "FreeUsageLimitError" in tail:
        return None
    global _cache
    with _cache_lock:
        now = time.monotonic()
        if _cache is not None and now - _cache[0] < _CACHE_SECONDS:
            return _cache[1]
        reset = probe_go_reset()
        _cache = (now, reset)
        return reset
