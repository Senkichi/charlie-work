from __future__ import annotations

from datetime import datetime
from typing import Any

from charlie_work import layout
from charlie_work.review_claim import reap_view
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _open_review_claims(self, now: datetime) -> list[dict[str, Any]]:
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

    from charlie_work.supervise import try_acquire_supervisor_lock

    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(self.paths.root))
    if lock is not None:
        try:
            result = self.dispatch_reviews(limit, now=resolved_now)
        finally:
            lock.release()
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

    sweep = self._run_review_reap_sweeps(resolved_now)
    verdict_result = sweep["verdict_result"]
    stalled = sweep["stalled"]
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
