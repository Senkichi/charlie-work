"""Launch-time role-chain selection (issue #2086).

:func:`select_role_entry` is the pure core: given a role chain and the
fleet-scoped quota ledger, it returns the first entry whose
``(harness, model)`` is not restricted at ``now``, plus the entries it
skipped. Every worker and reviewer launch site calls it through
:func:`select_for_launch`.

A chain of length 1 (no ``fallbacks:`` configured) short-circuits to its
primary without reading the per-model ledger -- the pre-#2086 behavior, byte
for byte. The one thing it does read is the harness-wide block (issue #2810):
a dead harness credential fails every launch on that harness, so a chain with
no fallback must stop too, and a chain with one on another harness must move to
it. Selection routes around a block exactly as around a quota window; an
exhausted chain is a ``harness_auth_blocked`` deferral, not ``provider_throttled``.
``fleet.harness_auth_block_enabled: false`` removes the block from every read.

The per-repo throttle windows (``state["throttled_until"]`` for workers,
``state["reviewer_quota"]`` for reviewers) keep their meaning of "this repo
may not launch the role". For a chained role, a per-repo window that the
ledger fully explains (it ends no later than the latest ledger restriction on
some chain entry) is **covered**: selection already routed around it, so the
launch proceeds on the selected entry (:func:`window_covered`). Explained means
the stored window is quota-derived (it carries the ``reason`` /
``adapter_kind`` provenance the writers stamp) **and** attributable to an
entry selection skipped on that adapter -- never merely "shorter than some
ledger restriction somewhere in the chain".

Issue #2279: a fallback's quota death can leave a per-repo window that
outlives the *primary's* restriction -- selection then returns the primary
with nothing skipped, and adapter-level provenance attributes the window to
nobody. The throttle writers therefore stamp the window with the dead
session's own role-chain ``(harness, model)`` (``throttle_harness`` /
``throttle_model``, or ``harness`` / ``model`` on ``reviewer_quota``); a
stamped window is covered when the stamp differs from the selected entry and
the ledger restricts the stamped entry at least as long. A per-repo window
the ledger does not explain -- an operator hold, a window from a session
launched before the ledger existed, an unstamped window -- still blocks, so
nothing that blocked before this module can silently stop blocking. When
every entry is restricted, selection returns ``None`` and the caller defers
exactly as the per-repo window always did.

Issue #2757: :func:`reselect_within_harness_caps` re-runs the selection with
the per-harness ceilings (``fleet_harness_caps.effective_harness_caps``) in mind --
an entry whose harness is at its ceiling is passed over (recorded as ``capped``,
not ``skipped``, because it carries no quota window) so a worker chain can fall
through to a harness with room. It is a no-op when no ceiling applies or the
selected harness has room.
"""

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

# Why an exhausted chain defers a launch (issue #2810 split the second out of the first):
# a quota window the ledger holds, or a harness whose CLI cannot authenticate.
REASON_PROVIDER_THROTTLED = "provider_throttled"
REASON_HARNESS_AUTH_BLOCKED = "harness_auth_blocked"

# Shared immutable default for ``RoleSelection.restrictions``.
_EMPTY_RESTRICTIONS: Mapping[tuple[str, str], datetime] = MappingProxyType({})


def _format_z(moment: datetime) -> str:
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return aware.replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SkippedEntry:
    """A chain entry selection passed over; ``harness_auth`` marks a harness-wide block."""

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
    """A chain entry passed over because its harness is at its concurrency ceiling.

    Issue #2757: unlike a :class:`SkippedEntry` there is no ``until`` -- the entry
    frees up when a live session on that harness exits, not at a wall-clock time --
    so it is kept apart from ``RoleSelection.skipped`` (which :func:`window_covered`
    reads as "this entry's quota is restricted until T").
    """

    index: int
    entry: RoleEntry

    def to_payload(self) -> dict[str, Any]:
        return {**self.entry.to_payload(), "index": self.index}


@dataclass(frozen=True)
class RoleSelection:
    """The outcome of one selection over a role chain.

    ``entry`` is ``None`` when every entry is restricted. ``skipped`` holds the
    restricted entries ahead of the selected one; :func:`window_covered`
    attributes a per-repo window to one of them.

    ``restrictions`` is the ledger snapshot the selection ran against
    (issue #2279): a window *stamped* with the ``(harness, model)`` whose
    death produced it is attributed even when selection skipped nothing --
    e.g. a fallback's quota window outliving the recovered primary. It is
    excluded from equality and hashing so a hand-built selection in a test
    compares equal to a ledger-read one.
    """

    chain: tuple[RoleEntry, ...]
    entry: RoleEntry | None
    index: int | None
    skipped: tuple[SkippedEntry, ...]
    restrictions: Mapping[tuple[str, str], datetime] = field(
        default=_EMPTY_RESTRICTIONS, compare=False
    )
    # Issue #2757: entries ahead of the selected one whose harness is at its
    # per-harness ceiling (``fleet_harness_caps.effective_harness_caps``). Empty
    # unless :func:`reselect_within_harness_caps` moved the selection.
    capped: tuple[CappedEntry, ...] = ()
    # The quota-ledger key of each ``chain`` entry (``role_chain.ledger_key``),
    # parallel to ``chain``. Empty means every entry's own ``key``; a selection
    # built where the repo's config is known carries the repo's keys, so a
    # remote entry is restricted per cloud task. Excluded from equality like
    # ``restrictions``.
    keys: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    def key_at(self, index: int) -> tuple[str, str]:
        """The ledger key of the chain entry at ``index``."""
        return self.keys[index] if index < len(self.keys) else self.chain[index].key

    @property
    def entry_key(self) -> tuple[str, str]:
        """The ledger key of the selected entry; raises when the chain is exhausted."""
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
        """Exhausted, and at least one entry was passed over for a dead harness credential."""
        return self.exhausted and any(item.harness_auth for item in self.skipped)

    @property
    def exhausted_reason(self) -> str:
        """The deferral reason for an exhausted chain (meaningful only when ``exhausted``)."""
        return self.exhausted_reason_or(REASON_PROVIDER_THROTTLED)

    def exhausted_reason_or(self, quota_reason: str) -> str:
        """``REASON_HARNESS_AUTH_BLOCKED`` for a dead-credential exhaustion, else ``quota_reason``.

        For a lane that keeps its own quota-deferral label (the local reviewer lane's
        ``reviewer_chain_exhausted``) but must still name a dead credential as its own cause.
        """
        return REASON_HARNESS_AUTH_BLOCKED if self.harness_auth_blocked else quota_reason

    @property
    def earliest_until(self) -> datetime | None:
        """When the first restricted entry frees up (the all-exhausted retry time)."""
        return min((item.until for item in self.skipped), default=None)

    def report_fields(self) -> dict[str, Any]:
        """Event/deferral payload fields describing this selection."""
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
        """:meth:`report_fields` for a chained role; ``{}`` for a length-1 chain.

        Keeps every pre-#2086 payload byte-identical when no ``fallbacks`` are
        configured.
        """
        return self.report_fields() if len(self.chain) > 1 else {}


def select_role_entry(
    chain: Sequence[RoleEntry],
    ledger: Mapping[tuple[str, str], datetime],
    now: datetime,
    keys: Sequence[tuple[str, str]] = (),
) -> tuple[RoleEntry | None, tuple[SkippedEntry, ...]]:
    """First chain entry not restricted at ``now``, and the restricted ones before it.

    Pure. A ledger ``until`` at or before ``now`` has expired and restricts
    nothing. An entry is also restricted by its harness's wide block (issue
    #2810, :func:`role_quota_ledger.effective_restriction`). ``keys`` are the
    entries' ledger keys (``RoleSelection.keys``; empty: each entry's own).
    Returns ``(None, skipped)`` when every entry is restricted.
    """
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
    """``fleet.harness_auth_block_enabled`` of ``config`` (True when the section is absent)."""
    return bool(getattr(getattr(config, "fleet", None), "harness_auth_block_enabled", True))


def ledger_for_chain(
    chain: Sequence[RoleEntry], *, harness_auth: bool = True
) -> dict[tuple[str, str], datetime]:
    """The ledger snapshot a selection over ``chain`` runs against. Never raises.

    A chain longer than 1 reads the whole ledger; a length-1 chain reads only
    the harness-wide blocks (see the module docstring) and, with
    ``harness_auth=False`` (the kill switch), nothing at all -- the pre-#2810
    behaviour byte for byte.
    """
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
    """Selection for a real launch: reads the fleet ledger (see :func:`ledger_for_chain`).

    Never raises -- the ledger readers degrade to an empty ledger.
    """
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
    """:func:`select_for_launch` for the repo ``config`` belongs to.

    Honors its harness-auth kill switch, and keys each remote entry by the
    repo's cloud task (:func:`role_chain.ledger_key`).
    """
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
    """Move ``selection`` past chain entries whose harness has no free slot (issue #2757).

    ``free_slots(harness)`` is the number of slots left under that harness's
    ceiling (``fleet_harness_caps.effective_harness_caps``), or ``None`` when
    the harness has no ceiling. When the selected entry's harness has room -- or
    ``None`` -- the SAME selection object is returned, so a harness with no
    ceiling, or one with room, changes nothing. Otherwise the chain is walked again from the
    top against the selection's own ledger snapshot: a ledger-restricted entry is
    ``skipped`` (it never became selectable), an entry on a full harness is
    ``capped``, and the first remaining entry is selected. Returns a selection
    with ``entry is None`` when every entry is one or the other -- the caller
    keeps its original selection and clamps the launch to zero instead of
    reporting a provider throttle, because nothing here is a quota restriction.
    """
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
    """True when the per-repo throttle window is explained by a restricted chain entry.

    Covered only when all of these hold; anything else (length-1 chains,
    operator holds, windows from unstamped pre-ledger sessions, a
    ``provider_auth`` cooldown, a window on an adapter no attributable entry
    uses, a window outlasting the attributable entry's restriction) is not,
    so the per-repo gate still blocks:

    * the role is chained and selection found an entry to launch on;
    * the window is quota-derived: ``reason`` is one of the failure kinds the
      ledger restricts on (``role_quota_ledger.RESTRICTING_FAILURE_KINDS``);
    * some **skipped** entry runs on ``adapter_kind`` and its ledger
      restriction lasts at least as long as ``per_repo_until`` -- or, when
      the window is stamped with the ``(harness, model)`` whose death
      produced it (issue #2279), the stamp differs from the selected entry,
      runs on ``adapter_kind``, and the ledger restricts it at least as long.

    The stamped-entry rule exists because selection can attribute nothing
    once the dying fallback's window outlives the *primary's* restriction:
    ``skipped`` is empty and adapter-level provenance cannot tell the two
    models apart. A stamp equal to the selected entry is never covered --
    an entry's own death window keeps blocking it -- and a stamp the ledger
    does not restrict, or restricts for less than the window, explains only
    part of the hold, so the window blocks.
    """
    if len(selection.chain) <= 1 or selection.entry is None:
        return False
    if reason not in role_quota_ledger.RESTRICTING_FAILURE_KINDS or adapter_kind is None:
        return False
    until = parse_iso_timestamp(per_repo_until)
    if until is None:
        return False
    until = until.replace(microsecond=0)  # the ledger stores whole seconds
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
    """:func:`window_covered` for the state's ``reviewer_quota`` record."""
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
    """Select the reviewer chain entry and the config derived for it (issue #2086)."""
    selection = select_for_config(config.reviewer.chain, config)
    return selection, reviewer_config_for(config, selection)


def selection_adapter_kind(selection: RoleSelection) -> str | None:
    """The ``WorkerView.adapter_kind`` of the selected entry's harness, if any."""
    if selection.entry is None:
        return None
    capabilities = HARNESS_REGISTRY.get(selection.entry.harness)
    return None if capabilities is None else capabilities.adapter_kind


# --- derived per-launch config ------------------------------------------------


def worker_config_for(config: Any, selection: RoleSelection) -> Any:
    """``config`` with ``worker`` pointed at the selected entry (identity at index 0)."""
    if not selection.is_fallback or selection.entry is None:
        return config
    entry = selection.entry
    return replace(config, worker=replace(config.worker, harness=entry.harness, model=entry.model))


def reviewer_config_for(config: Any, selection: RoleSelection) -> Any:
    """``config`` with ``reviewer`` pointed at the selected entry (identity at index 0).

    A fallback entry carries its own ``effort``; the primary's effort A/B
    experiment is a property of the primary, so it is switched off for a
    fallback launch rather than silently applied to a different model.
    """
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
    """``AdapterSettings`` for a worker launch on the selected entry.

    Index 0 is ``app._adapter_settings()`` unchanged. A fallback reuses the
    per-harness venv/env resolution for the entry's harness and pins the
    entry's model through both carriers the adapters read (``worker_model``
    for devin-shell, ``config.worker.model`` for claude-code).
    """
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


# --- post-launch bookkeeping ---------------------------------------------------


def stamp_launch(
    sessions_dir: Path | None, number: int, role: str, selection: RoleSelection
) -> bool:
    """Stamp the selected entry onto the launched session's sidecar. Never raises."""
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
    """``role_fallback_selected`` for a launch past the primary. Never raises.

    Routed through the caller's ``WriteGate`` (issue #1264): a dry-run pass
    emits nothing, and the gate carries the state path and repo.
    """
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
    """Stamp each launched reviewer session and emit the fallback event. Never raises."""
    for pr_number in launched_prs:
        stamp_launch(reviews_dir, pr_number, "reviewer", selection)
    if launched_prs:
        emit_fallback_selected(
            write_gate, role="reviewer", selection=selection, numbers=launched_prs
        )


def record_launch_quota_hit(
    selection: RoleSelection, until: Any, *, source: str = "launch_quota_hit"
) -> bool:
    """A reviewer launch hit the provider quota: restrict the entry it launched on."""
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
    """Record the Local path's ``QuotaConsequence.LEDGER_ONLY`` consequence.

    The Reviewer dispatch shell calls this when a Local launch error matches
    the throttle or quota markers. The hit teaches the Quota ledger but arms
    no per-repo ``reviewer_quota`` backoff; that backoff is armed only on the
    PR path by ``QuotaConsequence.REPO_BACKOFF`` while issue #2089 is open.
    The window is the provider's stated reset (plus the resume margin) when the
    error names one, else ``review_dispatch.quota_reset_hours`` -- the same
    targets the PR path's backoff uses.
    """
    from datetime import timedelta

    from .throttle_signatures import parse_reset_clock_time

    now = datetime.now(UTC)
    reset_at = parse_reset_clock_time(error_text, now) if error_text else None
    if reset_at is not None:
        until = reset_at + timedelta(seconds=config.runtime.throttle_resume_margin_s)
    else:
        until = now + timedelta(hours=config.review_dispatch.quota_reset_hours)
    return record_launch_quota_hit(selection, until, source=source)
