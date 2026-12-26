from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from ..atomic_write import write_json_atomic

logger = logging.getLogger(__name__)

STAMP_FILENAME = "field-list-probe.json"
STAMP_TTL_SECONDS = 24 * 60 * 60
KILL_SWITCH_ENV = "CHARLIE_FIELD_LIST_PROBE_CACHE"

_VALIDATED: dict[tuple[str, str], str] = {}


def enabled() -> bool:
    return os.environ.get(KILL_SWITCH_ENV, "").strip().lower() not in {"off", "0", "false"}


def digest_of(probes: list[tuple[str, str, Any]], slug: str) -> str:
    material = json.dumps([[c, f] for c, f, _ in probes] + [slug])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _key(state_dir: Path, slug: str) -> tuple[str, str]:
    return (str(state_dir), slug)


def is_fresh(state_dir: Path, slug: str, digest: str, *, now: float | None = None) -> bool:
    if not enabled():
        return False
    key = _key(state_dir, slug)
    if _VALIDATED.get(key) == digest:
        return True
    try:
        stamp = json.loads((state_dir / STAMP_FILENAME).read_text(encoding="utf-8"))
        validated_at = float(stamp["validated_at"])
        matches = stamp["digest"] == digest and stamp["repo"] == slug
    except (OSError, ValueError, KeyError, TypeError):
        return False
    age = (time.time() if now is None else now) - validated_at
    if matches and 0 <= age < STAMP_TTL_SECONDS:
        _VALIDATED[key] = digest
        return True
    return False


def record(state_dir: Path, slug: str, digest: str, *, now: float | None = None) -> None:
    if not enabled():
        return
    _VALIDATED[_key(state_dir, slug)] = digest
    stamp = {
        "digest": digest,
        "repo": slug,
        "validated_at": time.time() if now is None else now,
    }
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(state_dir / STAMP_FILENAME, stamp)
    except OSError as exc:
        logger.warning("Could not write field-list probe stamp: %s", exc)


def clear(state_dir: Path, slug: str) -> None:
    _VALIDATED.pop(_key(state_dir, slug), None)
    try:
        (state_dir / STAMP_FILENAME).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove field-list probe stamp: %s", exc)


def check_real_call(collab: Any, owner: str, name: str, outcome: Any) -> None:
    if not _VALIDATED:
        return
    from ..config import ConfigError
    from ._field_probes import probe_verdict
    from .circuit_breaker_transport import circuit_breaker_state_path

    slug = f"{owner}/{name}"
    repo_root = getattr(collab, "repo_root", None)
    if repo_root is None:
        return
    state_dir = circuit_breaker_state_path(getattr(collab, "runtime", None), repo_root).parent
    if _key(state_dir, slug) not in _VALIDATED:
        return
    rejected = probe_verdict(outcome).rejected
    if rejected is None:
        return
    clear(state_dir, slug)
    raise ConfigError(
        "GitHub rejected a field the cached schema validation had accepted "
        f"({', '.join(rejected)}); cleared the field-list probe stamp"
    )
