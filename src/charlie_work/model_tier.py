from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from . import role_quota_ledger
from .role_chain import RoleEntry, ledger_keys
from .fleet_harness_caps import effective_harness_caps
from .role_selection import (
    CappedEntry,
    RoleSelection,
    harness_auth_enabled,
    ledger_for_chain,
)
from .write_gate import WriteGate, require_write_gate

logger = logging.getLogger(__name__)

EVENT_TIER_SELECTED = "worker_model_tier_selected"
EVENT_TIER_FALLBACK = "worker_model_tier_fallback"

NO_ENTRY = "no_entry"
RESTRICTED = "restricted"
CONFLICTING = "conflicting_labels"
HARNESS_CAP = "harness_cap"
HOST_CAP = "host_cap"

_TOKEN = re.compile(r"[^a-z0-9]+")


def model_tiers(labels: Iterable[str], prefix: str) -> tuple[str, ...]:
    if not prefix:
        return ()
    folded = prefix.lower()
    tiers = {
        label[len(prefix) :].strip().lower()
        for label in labels
        if label.lower().startswith(folded)
    }
    return tuple(sorted(tier for tier in tiers if tier))


def model_in_tier(model: str, tier: str) -> bool:
    wanted = tier.strip().lower()
    name = model.strip().lower()
    if not wanted or not name:
        return False
    return name == wanted or wanted in _TOKEN.split(name)


def select_tier_entry(
    chain: Sequence[RoleEntry],
    tier: str,
    ledger: Mapping[tuple[str, str], datetime],
    now: datetime,
    keys: Sequence[tuple[str, str]] = (),
    free_slots: Callable[[str], int | None] | None = None,
) -> tuple[RoleSelection | None, str | None]:
    chain_tuple = tuple(chain)
    family = [
        (index, entry)
        for index, entry in enumerate(chain_tuple)
        if model_in_tier(entry.model, tier)
    ]
    if not family:
        return None, NO_ENTRY
    capped: list[CappedEntry] = []
    restricted = False
    for index, entry in family:
        harness, model = keys[index] if index < len(keys) else entry.key
        until, _harness_wide = role_quota_ledger.effective_restriction(ledger, harness, model, now)
        if until is not None:
            restricted = True
            continue
        if free_slots is not None and free_slots(entry.harness) == 0:
            capped.append(CappedEntry(index=index, entry=entry))
            continue
        selection = RoleSelection(
            chain=chain_tuple,
            entry=entry,
            index=index,
            skipped=(),
            restrictions=MappingProxyType(dict(ledger)),
            capped=tuple(capped),
            keys=tuple(keys),
        )
        return selection, None
    return None, RESTRICTED if restricted or not capped else HARNESS_CAP


def select_tier_for_launch(
    chain: Sequence[RoleEntry],
    tier: str,
    now: datetime | None = None,
    *,
    harness_auth: bool = True,
    keys: Sequence[tuple[str, str]] = (),
) -> tuple[RoleSelection | None, str | None]:
    chain_tuple = tuple(chain)
    ledger = ledger_for_chain(chain_tuple, harness_auth=harness_auth)
    return select_tier_entry(chain_tuple, tier, ledger, now or datetime.now(UTC), keys)


def select_for_config(
    chain: Sequence[RoleEntry], tier: str, config: Any, now: datetime | None = None
) -> tuple[RoleSelection | None, str | None]:
    chain_tuple = tuple(chain)
    caps = effective_harness_caps(config)

    def zero_cap_free_slots(harness: str) -> int | None:
        return 0 if caps.get(harness) == 0 else None

    ledger = ledger_for_chain(chain_tuple, harness_auth=harness_auth_enabled(config))
    return select_tier_entry(
        chain_tuple,
        tier,
        ledger,
        now or datetime.now(UTC),
        ledger_keys(chain_tuple, config),
        free_slots=zero_cap_free_slots,
    )


def emit_tier_selected(
    write_gate: WriteGate, *, tier: str, selection: RoleSelection, numbers: Sequence[int]
) -> None:
    require_write_gate(write_gate)
    try:
        write_gate.log_event(
            kind="worker_model_tier_selected",  # event-consumer: audit-only -- the routing already happened at launch; this is the per-launch record of which tier picked which chain entry, and the rollout step 5 canary's evidence (TIS-CW-6)
            payload={
                "role": "worker",
                "tier": tier,
                "numbers": list(numbers),
                **selection.report_fields(),
            },
        )
    except Exception as exc:  # noqa: BLE001 - instrumentation must never block a launch
        logger.warning("worker_model_tier_selected event failed: %s", exc)


def emit_tier_fallback(
    write_gate: WriteGate, *, tier: str, reason: str | None, numbers: Sequence[int]
) -> None:
    require_write_gate(write_gate)
    try:
        write_gate.log_event(
            kind="worker_model_tier_fallback",  # event-consumer: audit-only -- the issues already launch on the normal chain; this records the tier the chain could not serve and why, at warning level so the heartbeat's warning listing surfaces a chain missing a requested family (TIS-CW-6)
            payload={"role": "worker", "tier": tier, "reason": reason, "numbers": list(numbers)},
        )
    except Exception as exc:  # noqa: BLE001 - instrumentation must never block a launch
        logger.warning("worker_model_tier_fallback event failed: %s", exc)
