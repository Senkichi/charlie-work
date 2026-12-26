from __future__ import annotations

import json
import logging
from pathlib import Path

from .atomic_write import write_json_atomic
from .state import StateLockBusy, advisory_file_lock, utc_now

logger = logging.getLogger(__name__)


def _cache_key(
    pr_number: int, reviewed_head_sha: str, live_head_sha: str, queue_bot_login: str
) -> str:
    return f"{pr_number}:{reviewed_head_sha}:{live_head_sha}:{queue_bot_login}"


def load_cache_map(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, LookupError, ValueError):
        logger.warning(
            "queue-sync coverage cache %s unreadable; treating as empty "
            "(every previously-covered PR re-verifies this pass)",
            path,
        )
        return {}
    entries = data.get("covered") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(k): str(v) for k, v in entries.items() if isinstance(v, str)}


def _save_cache(path: Path, entries: dict[str, str]) -> None:
    write_json_atomic(path, {"version": 1, "generated_at": utc_now(), "covered": entries})


def is_covered_cached(
    path: Path,
    *,
    pr_number: int,
    reviewed_head_sha: str,
    live_head_sha: str,
    queue_bot_login: str,
    preloaded: dict[str, str] | None = None,
) -> bool:
    key = _cache_key(pr_number, reviewed_head_sha, live_head_sha, queue_bot_login)
    entries = preloaded if preloaded is not None else load_cache_map(path)
    return key in entries


def record_covered(
    path: Path,
    *,
    pr_number: int,
    reviewed_head_sha: str,
    live_head_sha: str,
    queue_bot_login: str,
) -> bool:
    key = _cache_key(pr_number, reviewed_head_sha, live_head_sha, queue_bot_login)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with advisory_file_lock(path):
            entries = load_cache_map(path)
            if key in entries:
                return True
            entries = {**entries, key: utc_now()}
            _save_cache(path, entries)
    except (StateLockBusy, OSError) as exc:
        logger.warning(
            "queue-sync coverage cache write failed at %s; skipping "
            "memoization of pr=%s (%s) (this pass's verdict is unaffected -- "
            "the check simply repeats next pass)",
            path,
            pr_number,
            exc,
        )
        return False
    return True


__all__ = ["is_covered_cached", "load_cache_map", "record_covered"]
