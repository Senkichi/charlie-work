from __future__ import annotations

import charlie_work.workflow as _wf
from charlie_work import host as _host
from charlie_work.command_result import CommandResult
from dataclasses import asdict, replace

from charlie_work.file_lock import try_acquire_byte_range_lock
from charlie_work.github import GraphQLBudgetError
from charlie_work.reconcile import (
    DriftItem,
    apply_fixes as apply_drift_fixes,
    detect_all_drift,
)
from charlie_work.state import StateLockBusy
from charlie_work.worker import iter_workers


def reconcile(
    self,
    *,
    fix: bool = False,
    skip_dead_session_sweep: bool = False,
    dry_run: bool | None = None,
) -> CommandResult:
    if dry_run is None:
        dry_run = getattr(self, "dry_run", False)
    supervisor_lock = None
    if fix and not dry_run:
        supervisor_lock = try_acquire_byte_range_lock(
            _wf.layout.supervisor_lock_path(self.paths.root)
        )
        if supervisor_lock is None:
            return CommandResult(
                True,
                "reconcile deferred: supervisor lock held",
                {"pass_skipped": True, "reason": "supervisor_lock_held"},
            )
    try:
        reaped = None
        if fix and not dry_run and iter_workers(self._layout.sessions_dir):
            try:
                reaped = _wf._classify_dead_sessions_and_update_throttle_state(
                    self._layout.sessions_dir,
                    self.paths.state_file,
                    self.gh,
                    self.config,
                    write_gate=self.write_gate,
                    fleet_dir_override=self.fleet_dir_override,
                )
            except StateLockBusy:
                return _wf._state_lock_busy_result("reconcile deferred: state lock held")
        result = self._reconcile_locked(
            fix=fix,
            skip_dead_session_sweep=True,
            dry_run=dry_run,
        )
        if reaped is None:
            return result
        return replace(result, data={**result.data, "dead_workers_reaped": reaped})
    finally:
        if supervisor_lock is not None:
            supervisor_lock.release()


def _reconcile_locked(
    self,
    *,
    fix: bool = False,
    skip_dead_session_sweep: bool = False,
    dry_run: bool = False,
) -> CommandResult:
    try:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            threshold = self.config.runtime.graphql_rate_limit_threshold
            sufficient, remaining, reset_at = self.gh.check_graphql_rate_limit(threshold)
            if not sufficient:
                if not dry_run:
                    state = _wf.append_event(
                        state,
                        "graphql_rate_limit_deferred",
                        {
                            "remaining": remaining,
                            "reset": reset_at,
                            "threshold": threshold,
                            "phase": "reconcile",
                        },
                        state_path=self.paths.state_file,
                    )
                    _wf.save_state(self.paths.state_file, state)
                return CommandResult(
                    True,
                    "reconcile deferred: GraphQL rate limit below threshold",
                    {
                        "deferred": True,
                        "deferred_reason": "graphql_rate_limit",
                        "graphql_remaining": remaining,
                        "graphql_reset": reset_at,
                        "graphql_threshold": threshold,
                    },
                )
            new_state = state
            try:
                now = _host.current().clock.now()
                drift = detect_all_drift(
                    self.gh,
                    state,
                    self.config,
                    repo_root=self.repo_root,
                    state_path=self.paths.state_file,
                    now=now,
                    host_effects=fix and not dry_run,
                    skip_dead_session_sweep=skip_dead_session_sweep,
                )
                fixed = False
                post_fix_drift: list[DriftItem] = []
                if fix and not dry_run and drift:
                    new_state = apply_drift_fixes(
                        self.gh,
                        state,
                        drift,
                        self.config,
                        repo_root=self.repo_root,
                        state_path=self.paths.state_file,
                    )
                    _wf.save_state(self.paths.state_file, new_state)
                    now = _host.current().clock.now()
                    post_fix_drift = detect_all_drift(
                        self.gh,
                        new_state,
                        self.config,
                        repo_root=self.repo_root,
                        state_path=self.paths.state_file,
                        now=now,
                        skip_dead_session_sweep=True,
                    )
                    fixed = len(post_fix_drift) == 0
                elif fix and dry_run and drift:
                    post_fix_drift = drift
            except GraphQLBudgetError as exc:
                if not dry_run:
                    new_state = self._record_event(
                        new_state,
                        "reconcile_pass_deferred",
                        {
                            "remaining": exc.remaining,
                            "reset": exc.reset_at,
                            "threshold": exc.threshold,
                            "fix": fix,
                            "deferred_reason": "graphql_rate_limit",
                        },
                    )
                    _wf.save_state(self.paths.state_file, new_state)
                return CommandResult(
                    True,
                    "reconcile deferred: GraphQL rate limit below threshold",
                    {
                        "deferred": True,
                        "deferred_reason": "graphql_rate_limit",
                        "graphql_remaining": exc.remaining,
                        "graphql_reset": exc.reset_at,
                        "graphql_threshold": exc.threshold,
                        "reconcile_pass_event_recorded": not dry_run,
                    },
                )
        message = f"found {len(drift)} drift item(s)"
        if fixed:
            message += " — fixed"
        elif drift:
            if dry_run and fix:
                message += " (dry-run; no changes applied)"
            elif fix and post_fix_drift:
                message += f" — partially fixed — {len(post_fix_drift)} item(s) remain"
            else:
                message += " (read-only; pass --fix to repair)"
        ok = not drift or fixed or (dry_run and fix)
        return CommandResult(
            ok,
            message,
            {
                "drift": [asdict(item) for item in drift],
                "fixed": fixed,
                "drift_before": len(drift),
                "drift_after": len(post_fix_drift),
                "remaining_drift": [asdict(item) for item in post_fix_drift],
            },
        )
    except StateLockBusy:
        return _wf._state_lock_busy_result("reconcile deferred: state lock held")
