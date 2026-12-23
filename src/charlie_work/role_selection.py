from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import role_quota_ledger
from .harnesses import HARNESS_REGISTRY
from .iso_timestamp import parse_iso_timestamp
from .role_chain import RoleEntry, ledger_keys
from .write_gate import WriteGate, require_write_gate

logger = logging.getLogger(__name__)

EVENT_ROLE_FALLBACK_SELECTED = "role_fallback_selected"

REASON_PROVIDER_THROTTLED = "provider_throttled"
REASON_HARNESS_AUTH_BLOCKED = "harness_auth_blocked"

_EMPTY_RESTRICTIONS: Mapping[tuple[str, str], datetime] = MappingProxyType({})


def _format_z(moment: datetime) -> str:
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return aware.replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SkippedEntry:
    index: int
    entry: RoleEntry
    until: datetime
    harness_auth: bool = False

    def to_payload(self) -> dict[str, Any]:
        payload = {**self.entry.to_payload(), "index": self.index, "until": _format_z(self.until)}
        if self.harness_auth:
            payload["harness_auth"] = True
        return payload


@dataclass(frozen=True)
class CappedEntry:
    index: int
    entry: RoleEntry

    def to_payload(self) -> dict[str, Any]:
        return {**self.entry.to_payload(), "index": self.index}


@dataclass(frozen=True)
class RoleSelection:
    chain: tuple[RoleEntry, ...]
    entry: RoleEntry | None
    index: int | None
    skipped: tuple[SkippedEntry, ...]
    restrictions: Mapping[tuple[str, str], datetime] = field(
        default=_EMPTY_RESTRICTIONS, compare=False
    )
    capped: tuple[CappedEntry, ...] = ()
    keys: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    def key_at(self, index: int) -> tuple[str, str]:
        return self.keys[index] if index < len(self.keys) else self.chain[index].key

    @property
    def entry_key(self) -> tuple[str, str]:
        if self.index is None:
            raise ValueError("an exhausted selection has no selected entry")
        return self.key_at(self.index)

    @property
    def is_fallback(self) -> bool:
        return self.index is not None and self.index > 0

    @property
    def exhausted(self) -> bool:
        return self.entry is None

    @property
    def harness_auth_blocked(self) -> bool:
        return self.exhausted and any(item.harness_auth for item in self.skipped)

    @property
    def exhausted_reason(self) -> str:
        return self.exhausted_reason_or(REASON_PROVIDER_THROTTLED)

    def exhausted_reason_or(self, quota_reason: str) -> str:
        return REASON_HARNESS_AUTH_BLOCKED if self.harness_auth_blocked else quota_reason

    @property
    def earliest_until(self) -> datetime | None:
        return min((item.until for item in self.skipped), default=None)

    def report_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "chain_length": len(self.chain),
            "chain_index": self.index,
            "skipped": [item.to_payload() for item in self.skipped],
        }
        if self.entry is not None:
            fields["harness"] = self.entry.harness
            fields["model"] = self.entry.model
        if self.exhausted and self.earliest_until is not None:
            fields["chain_retry_at"] = _format_z(self.earliest_until)
        if self.capped:
            fields["harness_capped"] = [item.to_payload() for item in self.capped]
        return fields

    def chain_report_fields(self) -> dict[str, Any]:
        return self.report_fields() if len(self.chain) > 1 else {}


def select_role_entry(
    chain: Sequence[RoleEntry],
    ledger: Mapping[tuple[str, str], datetime],
    now: datetime,
    keys: Sequence[tuple[str, str]] = (),
) -> tuple[RoleEntry | None, tuple[SkippedEntry, ...]]:
    skipped: list[SkippedEntry] = []
    for index, entry in enumerate(chain):
        harness, model = keys[index] if index < len(keys) else entry.key
        until, harness_wide = role_quota_ledger.effective_restriction(ledger, harness, model, now)
        if until is not None:
            skipped.append(
                SkippedEntry(index=index, entry=entry, until=until, harness_auth=harness_wide)
            )
            continue
        return entry, tuple(skipped)
    return None, tuple(skipped)


def build_selection(
    chain: Sequence[RoleEntry],
    ledger: Mapping[tuple[str, str], datetime],
    now: datetime,
    keys: Sequence[tuple[str, str]] = (),
) -> RoleSelection:
    chain_tuple = tuple(chain)
    entry, skipped = select_role_entry(chain_tuple, ledger, now, keys)
    return RoleSelection(
        chain=chain_tuple,
        entry=entry,
        index=None if entry is None else chain_tuple.index(entry),
        skipped=skipped,
        restrictions=MappingProxyType(dict(ledger)),
        keys=tuple(keys),
    )


def harness_auth_enabled(config: Any) -> bool:
    return bool(getattr(getattr(config, "fleet", None), "harness_auth_block_enabled", True))


def ledger_for_chain(
    chain: Sequence[RoleEntry], *, harness_auth: bool = True
) -> dict[tuple[str, str], datetime]:
    if len(chain) > 1:
        return role_quota_ledger.load_restrictions(harness_auth=harness_auth)
    return role_quota_ledger.load_harness_restrictions() if harness_auth else {}


def select_for_launch(
    chain: Sequence[RoleEntry],
    now: datetime | None = None,
    *,
    harness_auth: bool = True,
    keys: Sequence[tuple[str, str]] = (),
) -> RoleSelection:
    chain_tuple = tuple(chain)
    ledger = ledger_for_chain(chain_tuple, harness_auth=harness_auth)
    if not ledger and len(chain_tuple) <= 1:
        return RoleSelection(
            chain=chain_tuple, entry=chain_tuple[0], index=0, skipped=(), keys=tuple(keys)
        )
    resolved_now = now if now is not None else datetime.now(UTC)
    return build_selection(chain_tuple, ledger, resolved_now, keys)


def select_for_config(
    chain: Sequence[RoleEntry], config: Any, now: datetime | None = None
) -> RoleSelection:
    return select_for_launch(
        chain,
        now,
        harness_auth=harness_auth_enabled(config),
        keys=ledger_keys(chain, config),
    )


def reselect_within_harness_caps(
    selection: RoleSelection,
    free_slots: Callable[[str], int | None],
    now: datetime | None = None,
) -> RoleSelection:
    chosen = selection.entry
    if chosen is None or free_slots(chosen.harness) != 0:
        return selection
    resolved_now = now if now is not None else datetime.now(UTC)
    skipped: list[SkippedEntry] = []
    capped: list[CappedEntry] = []
    for index, entry in enumerate(selection.chain):
        harness, model = selection.key_at(index)
        until, harness_wide = role_quota_ledger.effective_restriction(
            selection.restrictions, harness, model, resolved_now
        )
        if until is not None:
            skipped.append(
                SkippedEntry(index=index, entry=entry, until=until, harness_auth=harness_wide)
            )
            continue
        if free_slots(entry.harness) == 0:
            capped.append(CappedEntry(index=index, entry=entry))
            continue
        return replace(
            selection, entry=entry, index=index, skipped=tuple(skipped), capped=tuple(capped)
        )
    return replace(selection, entry=None, index=None, skipped=tuple(skipped), capped=tuple(capped))


def window_covered(
    per_repo_until: Any,
    selection: RoleSelection,
    *,
    reason: str | None,
    adapter_kind: str | None,
    harness: str | None = None,
    model: str | None = None,
) -> bool:
    if len(selection.chain) <= 1 or selection.entry is None:
        return False
    if reason not in role_quota_ledger.RESTRICTING_FAILURE_KINDS or adapter_kind is None:
        return False
    until = parse_iso_timestamp(per_repo_until)
    if until is None:
        return False
    until = until.replace(microsecond=0)
    for item in selection.skipped:
        capabilities = HARNESS_REGISTRY.get(item.entry.harness)
        if capabilities is not None and capabilities.adapter_kind == adapter_kind:
            if until <= item.until:
                return True
    if isinstance(harness, str) and isinstance(model, str):
        capabilities = HARNESS_REGISTRY.get(harness)
        if (
            capabilities is not None
            and capabilities.adapter_kind == adapter_kind
            and (harness, model) != selection.entry_key
        ):
            stamped_until = selection.restrictions.get((harness, model))
            if stamped_until is not None and until <= stamped_until:
                return True
    return False


def reviewer_window_covered(state: Mapping[str, Any], selection: RoleSelection) -> bool:
    quota = state.get("reviewer_quota") or {}
    return window_covered(
        quota.get("throttled_until"),
        selection,
        reason=quota.get("reason"),
        adapter_kind=quota.get("adapter_kind"),
        harness=quota.get("harness"),
        model=quota.get("model"),
    )


def resolve_reviewer(config: Any) -> tuple[RoleSelection, Any]:
    selection = select_for_config(config.reviewer.chain, config)
    return selection, reviewer_config_for(config, selection)


def selection_adapter_kind(selection: RoleSelection) -> str | None:
    if selection.entry is None:
        return None
    capabilities = HARNESS_REGISTRY.get(selection.entry.harness)
    return None if capabilities is None else capabilities.adapter_kind


def worker_config_for(config: Any, selection: RoleSelection) -> Any:
    if not selection.is_fallback or selection.entry is None:
        return config
    entry = selection.entry
    return replace(config, worker=replace(config.worker, harness=entry.harness, model=entry.model))


def reviewer_config_for(config: Any, selection: RoleSelection) -> Any:
    if not selection.is_fallback or selection.entry is None:
        return config
    entry = selection.entry
    reviewer = replace(
        config.reviewer,
        harness=entry.harness,
        model=entry.model,
        effort=entry.effort,
        effort_experiment_fraction=0.0,
    )
    return replace(config, reviewer=reviewer)


def worker_settings_for(app: Any, selection: RoleSelection) -> Any:
    if not selection.is_fallback or selection.entry is None:
        return app._adapter_settings()
    entry = selection.entry
    base = app._adapter_settings(adapter=entry.harness)
    return replace(
        base,
        worker_model=entry.model,
        config=worker_config_for(app.config, selection),
        role="worker",
    )


def stamp_launch(
    sessions_dir: Path | None, number: int, role: str, selection: RoleSelection
) -> bool:
    if sessions_dir is None or selection.entry is None or selection.index is None:
        return False
    entry = selection.entry
    sidecar = role_quota_ledger.sidecar_path_for(Path(sessions_dir), entry.harness, number)
    stamp = role_quota_ledger.session_stamp(role, *selection.entry_key, selection.index)
    return role_quota_ledger.stamp_session(sidecar, stamp)


def emit_fallback_selected(
    write_gate: WriteGate,
    *,
    role: str,
    selection: RoleSelection,
    numbers: Sequence[int],
) -> None:
    if not selection.is_fallback:
        return
    require_write_gate(write_gate)
    try:
        write_gate.log_event(
            kind="role_fallback_selected",  # event-consumer: audit-only -- the actionable state is the fleet quota ledger selection already acted on; this is the per-launch record of which chain entries were skipped and until when (issue #2086)
            payload={"role": role, "numbers": list(numbers), **selection.report_fields()},
        )
    except Exception as exc:  # noqa: BLE001 - instrumentation must never block a launch
        logger.warning("role_fallback_selected event failed: %s", exc)


def after_review_launch(
    reviews_dir: Path | None,
    write_gate: WriteGate,
    selection: RoleSelection,
    launched_prs: Sequence[int],
) -> None:
    for pr_number in launched_prs:
        stamp_launch(reviews_dir, pr_number, "reviewer", selection)
    if launched_prs:
        emit_fallback_selected(
            write_gate, role="reviewer", selection=selection, numbers=launched_prs
        )


def record_launch_quota_hit(
    selection: RoleSelection, until: Any, *, source: str = "launch_quota_hit"
) -> bool:
    entry = selection.entry
    if entry is None:
        return False
    harness, model = selection.entry_key
    return role_quota_ledger.record_restriction(
        harness, model, until, reason="quota_exhausted", source=source, role="reviewer"
    )


def record_error_quota_hit(
    selection: RoleSelection, error_text: str | None, config: Any, *, source: str
) -> bool:
    from datetime import timedelta

    from .throttle_signatures import parse_reset_clock_time

    now = datetime.now(UTC)
    reset_at = parse_reset_clock_time(error_text, now) if error_text else None
    if reset_at is not None:
        until = reset_at + timedelta(seconds=config.runtime.throttle_resume_margin_s)
    else:
        until = now + timedelta(hours=config.review_dispatch.quota_reset_hours)
    return record_launch_quota_hit(selection, until, source=source)
