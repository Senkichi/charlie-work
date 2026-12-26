from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_EVENT_TYPE = re.compile(r'^\{"type":"([A-Za-z_]+)"')
_PRINT_LOG_ERROR = re.compile(
    r'^timestamp=(\S+) level=ERROR .*?(?:error\.error|cause)="((?:[^"\\]|\\.)*)"'
)
_ZEN_FREE_MODEL = re.compile(
    r"\bproviderID=opencode\b.*\bmodelID=\S*-free\b|\bmodelID=\S*-free\b.*\bproviderID=opencode\b"
)
_ZEN_RATE_LIMIT = re.compile(r"AI_(?:APICall|Retry)Error:.*Rate limit exceeded", re.IGNORECASE)
_FIELD_CAP = 400

ZEN_FREE_LIMIT_MARKER = "ZenFreeUsageLimitError"


def opencode_data_dir(sessions_dir: Path, issue_number: int) -> Path:
    return sessions_dir / "opencode-data" / f"issue-{issue_number}"


def _error_summary_from_event(event: dict) -> str:
    error = event.get("error") if isinstance(event, dict) else None
    if not isinstance(error, dict):
        return ""
    raw_data = error.get("data")
    data: dict = raw_data if isinstance(raw_data, dict) else {}
    name = error.get("name") or error.get("type") or ""
    retry_after_ms = event.get(
        "retryAfterMs", error.get("retryAfterMs", data.get("retryAfterMs", ""))
    )
    response = error.get("response") if isinstance(error.get("response"), dict) else {}
    body = data.get("responseBody", response.get("body", ""))
    parts = (
        f"name={name}",
        f"status={data.get('statusCode', error.get('status', ''))}",
        f"retryable={data.get('isRetryable', error.get('retryable', ''))}",
        f"retry-after-ms={retry_after_ms}",
        f"message={str(data.get('message', error.get('message', '')))[:_FIELD_CAP]}",
        f"body={str(body)[:_FIELD_CAP]}",
    )
    return "opencode error: " + " ".join(parts)


def _error_event_summary(line: str) -> str:
    try:
        event = json.loads(line)
    except ValueError:
        return line[:_FIELD_CAP]
    if isinstance(event, dict) and event.get("type") == "retry":
        return _error_summary_from_event(event)
    error = event.get("error") if isinstance(event, dict) else None
    if not isinstance(error, dict):
        return line[:_FIELD_CAP]
    summary = _error_summary_from_event(event)
    return summary or line[:_FIELD_CAP]


def last_text_event(log_text: str) -> str | None:
    last: str | None = None
    for line in log_text.splitlines():
        event = _EVENT_TYPE.match(line)
        if event is None:
            if _PRINT_LOG_ERROR.match(line) is not None:
                last = None
            continue
        kind = event.group(1)
        if kind == "text":
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            part = payload.get("part") if isinstance(payload, dict) else None
            if (
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and part["text"].strip()
            ):
                last = part["text"]
        elif kind in ("step_start", "tool_use", "error", "retry"):
            last = None
        elif kind == "step_finish":
            try:
                payload = json.loads(line)
            except ValueError:
                last = None
                continue
            part = payload.get("part") if isinstance(payload, dict) else None
            reason = part.get("reason") if isinstance(part, dict) else None
            if reason not in (None, "", "stop", "end-turn"):
                last = None
    return last


def event_text(event: dict[str, Any]) -> str:
    if event.get("type") != "text":
        return ""
    part = event.get("part")
    if isinstance(part, dict) and isinstance(part.get("text"), str):
        return part["text"]
    return ""


@dataclass(frozen=True)
class OpencodeProgress:
    turn_count: int
    tool_call_count: int
    texts: tuple[str, ...]


def session_progress(log_text: str) -> OpencodeProgress | None:
    texts: list[str] = []
    turns = tools = 0
    seen = False
    step_has_output = False
    for line in log_text.splitlines():
        event = _EVENT_TYPE.match(line)
        if event is None:
            if _PRINT_LOG_ERROR.match(line) is not None:
                seen = True
                if turns and not step_has_output:
                    turns -= 1
                step_has_output = True
                texts.append(provider_error_digest(line))
            continue
        kind = event.group(1)
        if kind == "retry":
            seen = True
            if turns and not step_has_output:
                turns -= 1
            step_has_output = True
            texts.append(_error_event_summary(line))
        elif kind == "step_start":
            seen = True
            if turns and not step_has_output:
                turns -= 1
            turns += 1
            step_has_output = False
        elif kind == "tool_use":
            seen = True
            tools += 1
            step_has_output = True
        elif kind == "text":
            seen = True
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            part = payload.get("part") if isinstance(payload, dict) else None
            if (
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and part["text"].strip()
            ):
                step_has_output = True
                texts.append(part["text"])
        elif kind == "error":
            seen = True
            if turns and not step_has_output:
                turns -= 1
            step_has_output = True
            texts.append(_error_event_summary(line))
    if turns and not step_has_output:
        turns -= 1
    if seen and not texts:
        digest = provider_error_digest(log_text)
        if digest:
            texts.append(digest)
    return OpencodeProgress(turns, tools, tuple(texts)) if seen else None


def provider_error_digest(log_text: str) -> str:
    collected: list[str] = []
    for line in log_text.splitlines():
        event = _EVENT_TYPE.match(line)
        if event is not None:
            kind = event.group(1)
            if kind in ("error", "retry"):
                collected.append(_error_event_summary(line))
            elif kind == "step_start":
                pass
            elif kind == "text":
                try:
                    payload = json.loads(line)
                except ValueError:
                    continue
                part = payload.get("part") if isinstance(payload, dict) else None
                text = part.get("text") if isinstance(part, dict) else None
                if isinstance(text, str) and text.strip():
                    collected.clear()
            elif kind == "tool_use":
                collected.clear()
            continue
        logged = _PRINT_LOG_ERROR.match(line)
        if logged is not None:
            ts = logged.group(1)
            header = line[: logged.start(2)]
            err = logged.group(2)[:_FIELD_CAP]
            if _ZEN_FREE_MODEL.search(header) and _ZEN_RATE_LIMIT.search(err):
                collected.append(
                    f"{ts} opencode stream error "
                    f"(FreeUsageLimitError {ZEN_FREE_LIMIT_MARKER}): {err}"
                )
            else:
                collected.append(f"{ts} opencode stream error: {err}")
    return "\n".join(collected)


def carries_work_output(log_text: str) -> bool:
    for line in log_text.splitlines():
        event = _EVENT_TYPE.match(line)
        if event is None:
            continue
        kind = event.group(1)
        if kind == "tool_use":
            return True
        if kind != "text":
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        part = payload.get("part") if isinstance(payload, dict) else None
        text = part.get("text") if isinstance(part, dict) else None
        if isinstance(text, str) and text.strip():
            return True
    return False
