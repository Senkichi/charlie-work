"""Parked-root stall notification delegate for ``OrchestratorApp`` (issue #3838)."""

from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.instrumentation import log_event
from charlie_work.parked_root_stall import (
    clear_parked_root_stall_baseline,
    parked_root_stall_event_payload,
    parked_root_stall_log_line,
    plan_parked_root_stall,
    record_parked_root_stall_signature,
)


def _maybe_emit_parked_root_stall(
    self,
    pass_data: dict[str, Any] | None = None,
) -> None:
    """Emit the long-parked dependency-root attention digest for one pass.

    The durable cadence marker is written only after the configured sink
    accepts the digest. A sink error therefore records
    ``parked_root_stall_notify_failed`` and leaves the next pass eligible to
    retry, without changing the pass result.
    """
    if self.dry_run:
        return
    threshold_hours = self.config.deescalation.parked_root_stall_threshold_hours
    if threshold_hours <= 0 or pass_data is None:
        return

    state_file = self.paths.state_file
    plan = None
    now = None
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        roots = _wf.sink_census(state)
        if not roots:
            cleared = clear_parked_root_stall_baseline(state)
            if cleared is not state:
                self.write_gate.save_state(cleared)
            return

        impact = _wf.compute_operator_queue_impact(self.gh, self.config, roots)
        now = self.host.clock.now()
        if not impact.observed:
            return
        plan = plan_parked_root_stall(
            state,
            impact,
            self.config,
            pass_data,
            now=now,
        )
        if plan.clear_marker:
            cleared = clear_parked_root_stall_baseline(state)
            if cleared is not state:
                self.write_gate.save_state(cleared)
            return

    if plan is None or not plan.fire or plan.signature is None or now is None:
        return
    if not self.config.notify.enabled:
        return

    digest = _wf.AttentionDigest(
        generated_at=_wf.utc_now(),
        repo=self.repo_root.name,
        transitions=(
            _wf.AttentionEntry(
                issue_number=0,
                adapter_kind="operator_queue",
                health="PARKED_ROOT_STALL",
                previous_health=None,
                last_log_line=parked_root_stall_log_line(plan.stalls),
                pid=None,
                terminal_tool=None,
                terminal_reason="long-parked dependency root is idling available worker capacity",
            ),
        ),
    )
    try:
        notify_result = _wf.emit_digest(self._layout.notify, digest)
    except Exception as exc:  # noqa: BLE001 - a sink must never fail the supervision pass
        log_event(
            state_file,
            "parked_root_stall_notify_failed",
            {"error": f"{type(exc).__name__}: {exc}"},
            repo=self.repo_root.name,
            level="warning",
        )
        return
    if not notify_result.ok:
        log_event(
            state_file,
            "parked_root_stall_notify_failed",
            {"error": notify_result.error or "notification sink failed"},
            repo=self.repo_root.name,
            level="warning",
        )
        return

    alerted_at = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    payload = parked_root_stall_event_payload(
        plan.stalls,
        zero_dispatchable=plan.zero_dispatchable,
        worker_slot_free=plan.worker_slot_free,
    )
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        state = record_parked_root_stall_signature(
            state,
            plan.signature,
            alerted_at=alerted_at,
        )
        state = self._record_event(state, "parked_root_stall", payload)
        self.write_gate.save_state(state)
