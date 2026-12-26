from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .claude_code import iter_claude_events
from .iso_timestamp import parse_iso_timestamp


def last_tool_call_timestamp(events_path: Path) -> datetime | None:
    last: datetime | None = None
    for event in iter_claude_events(events_path):
        if event.get("type") == "tool_call":
            parsed = parse_iso_timestamp(event.get("timestamp"))
            if parsed is not None:
                last = parsed
            continue
        if event.get("type") != "assistant":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list) or not any(
            isinstance(block, dict) and block.get("type") == "tool_use" for block in content
        ):
            continue
        parsed = parse_iso_timestamp(event.get("timestamp"))
        if parsed is not None:
            last = parsed
    return last
