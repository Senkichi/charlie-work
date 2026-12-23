from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from charlie_work import role_selection
from charlie_work.fleet_harness_caps import effective_harness_caps
from charlie_work.fleet_pause import FLEET_PAUSED, launch_pause_fields
from charlie_work.harnesses import HARNESS_REGISTRY
from charlie_work.state import is_throttled, read_state_snapshot

if TYPE_CHECKING:
    from charlie_work.workflow import OrchestratorApp

REASON_FLEET_LOCK_HELD = "fleet_lock_held"
REASON_FLEET_PAUSED = FLEET_PAUSED
REASON_PROVIDER_THROTTLED = role_selection.REASON_PROVIDER_THROTTLED
REASON_CONCURRENCY_CAP = "concurrency_cap"
REASON_LAUNCH_LOCK_INVALID = "launch_lock_invalid"

CLAMPED_BY_HARNESS_MAX = "harness_max"


@dataclass(frozen=True)
class WorkerLaunchDeferral:
    reason: str
    throttled_until: Any = None
    governor: Any = None
    ok: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def report_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = dict(self.extra)
        if self.reason in (REASON_PROVIDER_THROTTLED, role_selection.REASON_HARNESS_AUTH_BLOCKED):
            fields["throttled_until"] = self.throttled_until
        if self.governor is not None and self.governor.any_term_enabled:
            fields.update(self.governor.report_fields())
        return fields


def lock_free_launch_gates(
    app: OrchestratorApp,
) -> tuple[role_selection.RoleSelection | None, WorkerLaunchDeferral | None]:
    if (paused := launch_pause_fields(app)) is not None:
        return None, WorkerLaunchDeferral(REASON_FLEET_PAUSED, ok=True, extra=paused)

    selection = role_selection.select_for_config(app.config.worker.chain, app.config)
    caps = effective_harness_caps(app.config)

    def zero_cap_free_slots(harness: str) -> int | None:
        return 0 if caps.get(harness) == 0 else None

    uncapped_selection = selection
    selection = role_selection.reselect_within_harness_caps(selection, zero_cap_free_slots)
    if selection.exhausted:
        if selection.skipped:
            return selection, WorkerLaunchDeferral(
                selection.exhausted_reason,
                throttled_until=selection.report_fields().get("chain_retry_at"),
                extra=selection.report_fields(),
            )
        selection = uncapped_selection
    pre_state = read_state_snapshot(app.paths.state_file) or {}
    if is_throttled(pre_state) and not role_selection.window_covered(
        pre_state.get("throttled_until"),
        selection,
        reason=pre_state.get("throttle_reason"),
        adapter_kind=pre_state.get("throttle_adapter_kind"),
        harness=pre_state.get("throttle_harness"),
        model=pre_state.get("throttle_model"),
    ):
        return selection, WorkerLaunchDeferral(
            REASON_PROVIDER_THROTTLED, throttled_until=pre_state.get("throttled_until")
        )
    return selection, None


def _harness_free_slots(app: OrchestratorApp, gov: Any) -> dict[str, int]:
    free: dict[str, int] = {}
    if not effective_harness_caps(app.config):
        return free
    for harness in gov.harness_caps:
        slots = gov.harness_available(harness)
        if slots is not None:
            free[harness] = slots
    return free


def _apply_harness_caps(
    app: OrchestratorApp,
    selection: role_selection.RoleSelection,
    gov: Any,
    *,
    remote_budget: bool = False,
) -> tuple[role_selection.RoleSelection, Any]:
    if not effective_harness_caps(app.config) or selection.entry is None:
        return selection, gov
    reselected = role_selection.reselect_within_harness_caps(selection, gov.harness_available)
    if reselected.entry is None:
        if gov.dispatch_limit > 0:
            gov = replace(gov, dispatch_limit=0, clamped=True, clamped_by=CLAMPED_BY_HARNESS_MAX)
        return selection, gov
    if remote_budget and HARNESS_REGISTRY[reselected.entry.harness].remote:
        gov = gov.on_remote_budget()
    free = gov.harness_available(reselected.entry.harness)
    if free is not None and free < gov.dispatch_limit:
        gov = replace(gov, dispatch_limit=free, clamped=True, clamped_by=CLAMPED_BY_HARNESS_MAX)
    return reselected, gov
