from __future__ import annotations

from datetime import datetime, timedelta

import charlie_work.workflow as _wf
from charlie_work.local_work_park import publishes_pull_requests


def _maybe_reclaim_superseded_main_ci(self) -> None:
    if not self.config.main_ci_reclaim.enabled:
        return
    if not publishes_pull_requests(self.gh):
        return

    import logging

    logger = logging.getLogger(__name__)
    state_file = self.paths.state_file
    try:
        result = _wf.reclaim_superseded_main_ci_runs(
            self.gh,
            self.repo_root,
            default_branch=self.config.runners.default_branch,
            workflow_filename=self.config.main_ci_reclaim.workflow_filename,
        )
    except Exception as exc:  # noqa: BLE001 - containment is deliberate; see docstring
        with _wf.state_lock(state_file):
            state = _wf.load_state(state_file)
            state = self._record_event(
                state,
                "main_ci_reclaim_failed",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            self.write_gate.save_state(state)
        logger.warning("main_ci_reclaim pass raised an exception", exc_info=True)
        return

    if result.fetch_attempts > 1:
        with _wf.state_lock(state_file):
            state = _wf.load_state(state_file)
            state = self._record_event(
                state,
                "git_network_retry",
                {
                    "site": "main_ci_reclaim",
                    "command": "git fetch",
                    "attempts": result.fetch_attempts,
                    "ok": result.ok,
                },
            )
            self.write_gate.save_state(state)

    if not result.ok:
        with _wf.state_lock(state_file):
            state = _wf.load_state(state_file)
            state = self._record_event(state, "main_ci_reclaim_failed", {"error": result.error})
            self.write_gate.save_state(state)
        logger.warning("main_ci_reclaim pass failed: %s", result.error)
        return

    if not result.cancelled:
        logger.debug(
            "main_ci_reclaim: no superseded main CI runs to reclaim this pass "
            "(tip=%s, checked=%d)",
            result.tip_sha,
            result.candidates_checked,
        )
        return

    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        state = self._record_event(
            state,
            "main_ci_reclaim_cancelled",
            {
                "tip_sha": result.tip_sha,
                "cancelled_run_ids": [run.run_id for run in result.cancelled],
                "candidates_checked": result.candidates_checked,
                "skipped_not_ancestor": result.skipped_not_ancestor,
                "skipped_started_before_cancel": result.skipped_started_before_cancel,
                "cancel_errors": list(result.cancel_errors),
            },
        )
        self.write_gate.save_state(state)
    for run in result.cancelled:
        logger.info(
            "main_ci_reclaim: cancelled superseded main CI run %s (sha %s, was %s, created %s)",
            run.run_id,
            run.head_sha,
            run.status_before_cancel,
            run.created_at,
        )


def _maybe_reconcile_drift(self, *, now: datetime | None = None) -> None:
    if not self.config.reconcile_pass.enabled:
        return

    resolved_now = now if now is not None else self.host.clock.now()
    state_file = self.paths.state_file
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        if not _wf.is_reconcile_due(state):
            return

    next_reconcile_at = (
        (resolved_now + timedelta(minutes=self.config.reconcile_pass.interval_minutes))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    try:
        result = self._reconcile_locked(
            fix=True,
            skip_dead_session_sweep=True,
            dry_run=self.dry_run,
        )
    except Exception as exc:  # noqa: BLE001 - containment is deliberate; see docstring
        with _wf.state_lock(state_file):
            state = _wf.load_state(state_file)
            state = _wf.arm_reconcile_pass(state, next_reconcile_at)
            state = self._record_event(
                state,
                "reconcile_pass_failed",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            self.write_gate.save_state(state)
        return

    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        state = _wf.arm_reconcile_pass(state, next_reconcile_at)
        data = result.data
        if data.get("pass_skipped"):
            state = self._record_event(
                state,
                "reconcile_pass_skipped",
                {"reason": data.get("reason")},
            )
        elif data.get("deferred"):
            if not data.get("reconcile_pass_event_recorded"):
                state = self._record_event(
                    state,
                    "reconcile_pass_deferred",
                    {
                        "deferred_reason": data.get("deferred_reason"),
                        "graphql_remaining": data.get("graphql_remaining"),
                        "graphql_reset": data.get("graphql_reset"),
                        "graphql_threshold": data.get("graphql_threshold"),
                    },
                )
        else:
            drift_before = data.get("drift_before", 0)
            drift_after = data.get("drift_after", 0)
            state = self._record_event(
                state,
                "reconcile_pass_completed",
                {
                    "ok": result.ok,
                    "drift_detected": drift_before,
                    "drift_fixed": drift_before - drift_after,
                    "drift_remaining": drift_after,
                },
            )
        self.write_gate.save_state(state)
