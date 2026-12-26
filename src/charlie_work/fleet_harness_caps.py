from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from .config_validation import FieldError
from .harnesses import HARNESS_REGISTRY

if TYPE_CHECKING:
    from .config import OrchestratorConfig

KEY = "max_concurrent_sessions_by_harness"


def freeze_harness_caps(raw: object) -> Mapping[str, int]:
    if not isinstance(raw, Mapping):
        raise FieldError(KEY, "mapping of harness name to non-negative int", raw, "type")
    caps: dict[str, int] = {}
    for harness, cap in raw.items():
        if not isinstance(harness, str) or harness not in HARNESS_REGISTRY:
            raise FieldError(
                KEY,
                f"a registered harness name (valid: {', '.join(sorted(HARNESS_REGISTRY))})",
                harness,
            )
        if isinstance(cap, bool) or not isinstance(cap, int):
            raise FieldError(f"{KEY}.{harness}", "non-negative int", cap, "type")
        if cap < 0:
            raise FieldError(f"{KEY}.{harness}", ">= 0", cap)
        caps[harness] = cap
    return MappingProxyType(caps)


def effective_harness_caps(config: OrchestratorConfig) -> Mapping[str, int]:
    caps = dict(config.fleet.max_concurrent_sessions_by_harness)
    cloud = config.cloud
    cloud_usable = (
        cloud.enabled
        and bool(cloud.trigger_id.strip())
        and bool(cloud.fire_token_env.strip())
        and cloud.has_launch_wrapper
    )
    for harness in [*caps, *(entry.harness for entry in config.worker.chain)]:
        capabilities = HARNESS_REGISTRY.get(harness)
        if capabilities is None or not capabilities.remote:
            continue
        if cloud_usable:
            caps.setdefault(harness, cloud.max_concurrent_sessions)
        else:
            caps[harness] = 0
    return MappingProxyType(caps)


def leading_remote_harnesses(config: OrchestratorConfig) -> tuple[str, ...]:
    leading: dict[str, None] = {}
    for entry in config.worker.chain:
        capabilities = HARNESS_REGISTRY.get(entry.harness)
        if capabilities is None or not capabilities.remote:
            break
        leading[entry.harness] = None
    return tuple(leading)


def has_live_cap(caps: Mapping[str, int]) -> bool:
    return any(cap > 0 for cap in caps.values())
