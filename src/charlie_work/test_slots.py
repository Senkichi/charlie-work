from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from .config_validation import AtLeastOne, NonNeg, Positive, Typed
from .fleet_paths import fleet_dir

PLUGIN_MODULE = "test_slot_plugin"
PLUGIN_DIR_NAME = "plugins/test_slot"

ENV_DIR = "CHARLIE_TEST_SLOT_DIR"
ENV_COUNT = "CHARLIE_TEST_SLOT_COUNT"
ENV_MIN_ITEMS = "CHARLIE_TEST_SLOT_MIN_ITEMS"
ENV_TIMEOUT = "CHARLIE_TEST_SLOT_WAIT_TIMEOUT_SECONDS"
ENV_ROLE = "CHARLIE_TEST_SLOT_ROLE"
ROLE_AGENT = "agent"
ROLE_GATE = "gate"
TIMEOUT_RECORD_DIR = "timeouts"

_XDIST_WIDTH_VAR = "PYTEST_XDIST_AUTO_NUM_WORKERS"


@dataclass(frozen=True)
class SlotPoolConfig:
    enabled: Annotated[bool, Typed] = True
    width: Annotated[int, Typed, AtLeastOne] = 4
    min_items: Annotated[int, Typed, NonNeg] = 300
    wait_timeout_seconds: Annotated[int, Typed, Positive] = 480


def slot_count(width: int, cpu_count: int | None = None) -> int:
    cpus = os.cpu_count() if cpu_count is None else cpu_count
    return max(2, (cpus or 0) // max(1, width))


def slot_dir() -> Path:
    return fleet_dir() / "test-slots"


def plugin_dir() -> Path:
    return Path(__file__).resolve().parents[2] / PLUGIN_DIR_NAME


def _prepend(value: str, existing: str | None) -> str:
    return os.pathsep.join([value, existing]) if existing else value


def arm_env(
    cfg: SlotPoolConfig,
    *,
    role: str,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    if not cfg.enabled:
        return {}
    env = os.environ if base_env is None else base_env
    return {
        "PYTHONPATH": _prepend(str(plugin_dir()), env.get("PYTHONPATH")),
        "PYTEST_PLUGINS": ",".join(filter(None, [PLUGIN_MODULE, env.get("PYTEST_PLUGINS")])),
        _XDIST_WIDTH_VAR: str(cfg.width),
        ENV_DIR: str(slot_dir()),
        ENV_COUNT: str(slot_count(cfg.width)),
        ENV_MIN_ITEMS: str(cfg.min_items),
        ENV_TIMEOUT: str(cfg.wait_timeout_seconds),
        ENV_ROLE: role,
    }


def drain_wait_timeouts(
    directory: Path,
    emit: Callable[[dict[str, Any]], None],
) -> int:
    records = directory / TIMEOUT_RECORD_DIR
    try:
        pending = sorted(records.glob("*.json"))
    except OSError:
        return 0
    emitted = 0
    for path in pending:
        claimed = path.with_suffix(".claimed")
        try:
            path.replace(claimed)
        except OSError:
            continue
        try:
            payload = json.loads(claimed.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        finally:
            claimed.unlink(missing_ok=True)
        if isinstance(payload, dict):
            emit(payload)
            emitted += 1
    return emitted
