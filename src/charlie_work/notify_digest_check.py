from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

NOTIFY_DIGEST_STALE_HOURS = 72

_TAIL_BYTES = 1024 * 1024


@dataclass(frozen=True)
class DigestProbe:
    exists: bool
    age_hours: float | None
    age_source: str
    error: str | None = None


def probe_digest_file(
    path: Path,
    *,
    now: datetime | None,
    parse_iso: Callable[[str | None], datetime | None],
) -> DigestProbe:
    resolved_now = now if now is not None else datetime.now(timezone.utc)

    try:
        stat_result = path.stat()
    except FileNotFoundError:
        return DigestProbe(exists=False, age_hours=None, age_source="missing")
    except OSError as exc:
        return DigestProbe(exists=False, age_hours=None, age_source="unreadable", error=str(exc))

    last_generated = None
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, stat_result.st_size - _TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="surrogateescape")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                raw = entry.get("generated_at")
                if isinstance(raw, str):
                    last_generated = parse_iso(raw)
            break
    except OSError:
        pass

    if last_generated is not None:
        age = resolved_now - last_generated
        age_source = f"generated_at={last_generated.isoformat()}"
    else:
        age = resolved_now - datetime.fromtimestamp(stat_result.st_mtime, timezone.utc)
        age_source = "mtime (no parseable generated_at in tail)"

    return DigestProbe(exists=True, age_hours=age.total_seconds() / 3600.0, age_source=age_source)
