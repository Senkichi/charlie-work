"""Standalone review-claim reap delegates for ``OrchestratorApp`` (issue #1874).

Extracted out of ``state_operator_commands.py`` in this same PR's rework round:
the new ``reap_reviews`` / ``_open_review_claims`` pair pushed that module past
its 1000-line ``file_size_ratchet_baseline`` mark. Per the established facade
re-export pattern (``workflow_delegation``, used across every submodule of this
package), the implementation lives here as plain top-level ``def``s; the
installer discovers this module the same way it discovers its siblings and
re-attaches each function onto ``OrchestratorApp`` as a class attribute, so
``app.reap_reviews(...)`` and ``self._open_review_claims(...)`` keep working
with no change at any call site (``cli.py``, the test suite).

Names reached through ``_wf.`` (module-object seam, design Section 3.1 rule 2,
#1627): ``charlie_work.workflow``'s ``CommandResult`` and the Tier-D
``load_state_locked`` seam -- the same convention
``state_operator_commands.py`` documents for its own sibling delegates.
Reviewer liveness reads go through ``self.host.probe``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from charlie_work import layout
from charlie_work.review_claim import reap_view
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _open_review_claims(self, now: datetime) -> list[dict[str, Any]]:
    """Read-only scan of open review-dispatch claims for ``reap_reviews``.

    Reports each PR whose ``review_dispatch_status`` is ``pending`` or
    ``dispatched`` with the liveness/staleness facts the stalled-review sweep
    applies, so ``--dry-run`` can show which claims a reap would act on
    without mutating state, checkouts, or sidecars.

    ``would_reap`` comes from ``review_claim.decide.reap_view`` with
    ``sidecar_fresh=False``, so it ignores the sweep's fresh-Sidecar exemption
    (issue 2162) and its Sidecar-driven branch.

    ``load_state_locked`` is reached through ``_wf`` because the suite patches
    it on ``charlie_work.workflow`` (the Tier-D convention documented in this
    module's sibling delegates); reviewer liveness reads ``self.host.probe``.
    """
    state = _wf.load_state_locked(self.paths.state_file)
    claims: list[dict[str, Any]] = []
    for pr_key, entry in (state.get("prs") or {}).items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("review_dispatch_status")
        pr_number: Any = int(pr_key) if str(pr_key).isdigit() else pr_key
        pid = None
        pid_alive = False
        if status == "review_dispatch_dispatched":
            pid = entry.get("reviewer_pid")
            pid_alive = pid is not None and self.host.probe.is_alive(
                pid, entry.get("reviewer_process_start_time")
            )
            view = reap_view(entry, now=now, is_alive=lambda: pid_alive)
        else:
            view = reap_view(entry, now=now, is_alive=lambda: False)
        if view is None:
            continue
        row = {"pr": pr_number, "status": view.stage}
        if view.stage == "dispatched":
            row["reviewer_pid"] = pid
            row["pid_alive"] = pid_alive
        row["claim_at"] = view.claim_at
        row["stale"] = view.stale
        row["would_reap"] = view.would_reap
        claims.append(row)
    return claims


def reap_reviews(self, limit: int | None = None) -> CommandResult:
    """Force-reap dead review claims without waiting for a loop pass (issue #1874).

    The dead-reviewer reap normally runs inside ``dispatch_reviews`` at the
    top of each ``loop()`` pass. When no pass runs — a supervisor wedged
    mid-pass, or a sibling repo's lane overrunning the serial fleet pass — a
    dead reviewer's claim sits open past every stale threshold: the
    heartbeat flags it (``review-liveness`` anomaly, 45-minute reporting
    threshold) but nothing acts, because no code path outside a pass reached
    the sweep. This command is that path.

    Two modes, keyed on this repo's supervisor lock:

    - **Lock free** — acquire it (the ``bash-rats --once`` pattern) and run
      ``dispatch_reviews``, which performs the full reap block and then
      re-dispatches freed claims in the same invocation. The lock closes the
      governor read→launch double-dispatch window against a live supervisor.
    - **Lock held** — a live or wedged supervisor owns this repo's lane.
      Run only the reap block (``_run_review_reap_sweeps``): the sweeps
      never launch a reviewer, so the double-dispatch window the lock exists
      to close cannot arise, and reaping must not wait on the wedge the
      operator is investigating. Freed claims re-dispatch on the next pass
      that runs (or once the wedge is killed).

    ``--dry-run`` never reaches the sweeps: ``reap_sidecar`` /
    ``remove_review_checkout`` delete outside the write gate, so the preview
    is a read-only claim scan (``_open_review_claims``) reporting liveness
    and staleness against the sweep's own predicates.
    """
    resolved_now = self.host.clock.now()

    if self.dry_run:
        claims = self._open_review_claims(resolved_now)
        reapable = [c["pr"] for c in claims if c["would_reap"]]
        return CommandResult(
            True,
            f"dry-run: {len(reapable)} of {len(claims)} open review claim(s) would be reaped",
            {
                "dry_run": True,
                "claims": claims,
                "reapable": reapable,
            },
        )

    # Lazy import, same as cli.py's bash-rats handler: supervise is a heavy
    # module and this is the only call site in the module that needs it.
    from charlie_work.supervise import try_acquire_supervisor_lock

    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(self.paths.root))
    if lock is not None:
        try:
            result = self.dispatch_reviews(limit, now=resolved_now)
        finally:
            lock.release()
        # ``kind=`` by keyword for readability; the event-kind scanner
        # derives the kind slot from the callee's signature (#2481), so
        # either spelling resolves.
        self.write_gate.log_event(
            kind="review_reap_invoked",
            payload={
                "mode": "reap_and_dispatch",
                "launched_count": result.data.get("launched_count"),
            },
        )
        data = dict(result.data)
        data["mode"] = "reap_and_dispatch"
        return CommandResult(result.ok, result.message, data)

    # Lock held: a supervisor owns this repo's lane — possibly the wedged
    # pass this command exists to route around. Reap anyway; the sweeps
    # never launch a reviewer, so the lock's double-dispatch window cannot
    # open, and every write inside the sweeps is state_lock-serialized and
    # merge-on-write safe against a concurrent pass (issue #594).
    sweep = self._run_review_reap_sweeps(resolved_now)
    verdict_result = sweep["verdict_result"]
    stalled = sweep["stalled"]
    # Same keyword-kind shape as the lock-free branch above.
    self.write_gate.log_event(
        kind="review_reap_invoked",
        payload={
            "mode": "reap_only",
            "dispatch_skipped": "supervisor_lock_held",
            "stalled_count": len(stalled),
            "reaped_prs": [entry.get("pr") for entry in stalled],
        },
    )
    return CommandResult(
        True,
        f"reaped {len(stalled)} stalled review claim(s); dispatch skipped "
        "(supervisor lock held — freed claims re-dispatch on the next pass)",
        {
            "mode": "reap_only",
            "dispatch_skipped": "supervisor_lock_held",
            "stalled": stalled,
            "recorded_verdicts": verdict_result.get("recorded", []),
            "missed_verdicts": verdict_result.get("missed", []),
            "reconciled_verdicts": sweep["reconciled_verdicts"],
            "reaped_checkouts": sweep["reaped_checkouts"],
            "orphaned_checkouts": sweep["orphaned_checkouts"],
        },
    )
