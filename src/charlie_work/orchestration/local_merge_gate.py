from __future__ import annotations

from typing import Any

import charlie_work.local_gate.apply as local_gate_apply
import charlie_work.local_gate.gather as local_gate_gather
import charlie_work.workflow as _wf
from charlie_work import local_suite_runner
from charlie_work.env_sanitize import build_local_gate_env
from charlie_work.local_approval_carry import approval_survives_live_diff
from charlie_work.local_gate.decide import decide_claim, decide_left_approved
from charlie_work.local_gate.model import (
    ABORT_STREAK_LIMIT,
    CLAIM_KEYS,
    CLEARED_CLAIM,
    MAX_ORPHANS,
    MAX_RESYNCS,
    GateClaim,
    GateCounters,
    RelaunchReason,
    abort_streak_updates,
    claim_updates,
    counter_updates,
    decode_gate,
)
from charlie_work.local_gate.recovery import recovered_landed_head
from charlie_work.local_gate_infra import (
    LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES,  # noqa: F401  (re-export; defined with the classifier)
)
from charlie_work.local_lane import (
    branch_diff,
    branch_head_sha,
    ensure_branch_worktree,
    local_base_branch,
    local_pr_records,
    resolve_ref_sha_pair,
    suite_command_argv,
)
from charlie_work.orchestration.local_gate_finalize import LOCAL_SUITE_PASSED_FIELDS
from charlie_work.selection_wrapper import DISABLED, ENFORCED, SHADOW, gate_selection
from charlie_work.worktree import (
    _merge_update_rework_branch,
)

LOCAL_SUITE_CLAIM_FIELDS = CLAIM_KEYS
LOCAL_SUITE_GATE_MAX_RESYNCS = MAX_RESYNCS
LOCAL_SUITE_GATE_MAX_ORPHANS = MAX_ORPHANS
LOCAL_GATE_ABORT_STREAK_LIMIT = ABORT_STREAK_LIMIT


def _local_merge_approved(self) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    state = _wf.load_state_locked(self.paths.state_file)
    records = sorted(local_pr_records(state).items(), key=lambda kv: int(kv[0]))
    gate_in_flight = self._local_gate_any_in_flight(records)

    for pr_key, record in records:
        pr_number = int(pr_key)
        issue_number = int(record.get("issue_number") or pr_number)
        entry: dict[str, Any] = {"issue": issue_number, "pr": pr_number}
        branch = str(record.get("branch") or record.get("headRefName") or "")
        base_ref = str(record.get("baseRefName") or local_base_branch(self.repo_root) or "HEAD")
        claimed = bool(record.get("local_suite_pid"))

        if record.get("status") != "approved":
            if any(record.get(field) for field in LOCAL_SUITE_PASSED_FIELDS):
                self._local_gate_update(
                    pr_key, {field: None for field in LOCAL_SUITE_PASSED_FIELDS}
                )
            if claimed:
                self._local_gate_abort(
                    pr_key,
                    record,
                    branch=branch,
                    reason="record left approved with a suite in flight",
                )
                entry["outcome"] = "gate_aborted"
                step = decide_left_approved(
                    decode_gate(record).abort_streak, record.get("reviewed_patch_id")
                )
                self._local_gate_update(pr_key, abort_streak_updates(step.streak))
                entry["abort_streak"] = step.streak.count
                if step.escalate:
                    entry["outcome"] = "error"
                    entry["detail"] = step.detail
                    self._local_merge_error_escalate(
                        pr_number,
                        issue_number,
                        branch,
                        step.detail,
                        reason="local_gate_abort_streak_exceeded",
                    )
                results.append(entry)
            continue

        decision = self._review_decision(pr_number)
        reviewed_head = decision.get("reviewed_head_sha")
        live_head = branch_head_sha(self.repo_root, branch) if branch else None

        if live_head is None:
            if claimed:
                self._local_gate_abort(
                    pr_key,
                    record,
                    branch=branch,
                    reason=f"branch {branch!r} does not resolve",
                )
            else:
                recovered_head = recovered_landed_head(
                    self.repo_root, record, reviewed_head=reviewed_head, base_ref=base_ref
                )
                if recovered_head is not None:
                    self._local_gate_finalize_merge(
                        pr_key=pr_key,
                        record=record,
                        entry=entry,
                        branch=branch,
                        base_ref=base_ref,
                        live_head=recovered_head,
                        decision=decision,
                        recovered_head=recovered_head,
                    )
                    results.append(entry)
                    continue
            entry["outcome"] = "error"
            entry["detail"] = f"branch {branch!r} does not resolve"
            results.append(entry)
            continue
        live_diff = branch_diff(self.repo_root, base_ref, branch)
        if live_diff == "":
            self._local_finalize_landed(
                pr_key=pr_key,
                record=record,
                entry=entry,
                branch=branch,
                base_ref=base_ref,
                live_head=live_head,
                decision=decision,
            )
            results.append(entry)
            continue

        expected_head = record.get("local_suite_head") if claimed else reviewed_head
        if expected_head and expected_head != live_head:
            if not approval_survives_live_diff(live_diff, self.repo_root, base_ref, decision):
                if claimed:
                    self._local_gate_abort(
                        pr_key,
                        record,
                        branch=branch,
                        reason="branch head moved under the gate",
                    )
                entry["outcome"] = "skipped_head_moved"
                results.append(entry)
                continue

        stale_pairing_counters: GateCounters | None = None
        if record.get("local_suite_passed_head") and not claimed:
            if self._local_gate_passed_pairing_current(record, live_head=live_head):
                if self._local_gate_finalize_merge(
                    pr_key=pr_key,
                    record=record,
                    entry=entry,
                    branch=branch,
                    base_ref=base_ref,
                    live_head=live_head,
                    decision=decision,
                ):
                    gate_in_flight = True
                results.append(entry)
                continue
            nxt = decode_gate(record).counters.bumped(RelaunchReason.RESYNC)
            passed_clear = {field: None for field in LOCAL_SUITE_PASSED_FIELDS}
            if nxt.resync > LOCAL_SUITE_GATE_MAX_RESYNCS:
                self._local_gate_update(pr_key, passed_clear)
                detail = (
                    f"base or head moved after a green merge-gate run and the resync bound "
                    f"({LOCAL_SUITE_GATE_MAX_RESYNCS}) is spent for pr-{pr_number}; "
                    "cannot converge on a tested pairing"
                )
                entry["outcome"] = "error"
                entry["detail"] = detail
                self._local_merge_error_escalate(pr_number, issue_number, branch, detail)
                results.append(entry)
                continue
            updates = {**passed_clear, **counter_updates(nxt)}
            self._local_gate_update(pr_key, updates)
            record = {**record, **updates}
            stale_pairing_counters = nxt

        if claimed:
            if self._local_gate_poll(
                pr_key=pr_key,
                record=record,
                entry=entry,
                branch=branch,
                base_ref=base_ref,
                live_head=live_head,
                decision=decision,
            ):
                gate_in_flight = True
            results.append(entry)
            continue

        if self._local_gate_adopt(pr_key=pr_key, record=record, entry=entry):
            gate_in_flight = True
            results.append(entry)
            continue

        if gate_in_flight:
            entry["outcome"] = "deferred"
            entry["detail"] = "another local merge gate is in flight"
            self._local_gate_event(
                "local_merge_deferred",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "detail": "another local merge gate is in flight",
                },
            )
            results.append(entry)
            continue

        gate_in_flight = self._local_gate_launch(
            pr_key=pr_key,
            record=record,
            entry=entry,
            branch=branch,
            base_ref=base_ref,
            decision=decision,
            reason="resync" if stale_pairing_counters is not None else "new",
            counters=(
                stale_pairing_counters
                if stale_pairing_counters is not None
                else decode_gate(record).counters
            ),
        )
        results.append(entry)
    return results


def _local_gate_any_in_flight(
    self,
    records: list[tuple[str, dict[str, Any]]],
) -> bool:
    approved_records = sum(1 for _pr_key, record in records if record.get("status") == "approved")
    for pr_key, record in records:
        if record.get("local_suite_pid"):
            return True
        if record.get("status") != "approved":
            continue
        if approved_records > 1 and self._local_gate_passed_pairing_current(record):
            return True
        paths = local_suite_runner.suite_gate_paths(self.paths.dispatches, int(pr_key))
        if self._local_gate_live_runner_meta(paths) is not None:
            return True
    return False


def _local_gate_event(
    self,
    kind: str,
    payload: dict[str, Any],
    *,
    level: str | None = None,
) -> None:
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = self._record_event(  # event-consumer: audit-only -- forwarding wrapper; the literal kind is chosen at each self._local_gate_event(...) call site, which is itself scanned (same shape as WriteGate.append_event)
            state, kind, payload, level=level
        )
        self.write_gate.save_state(state)


def _local_gate_update(
    self,
    pr_key: str,
    updates: dict[str, Any],
    *,
    event: tuple[str, dict[str, Any]] | None = None,
) -> None:
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(pr_key, {})
        state["prs"][pr_key] = {**pr_state, **updates}
        if event is not None:
            kind, payload = event
            state = self._record_event(  # event-consumer: audit-only -- forwarding wrapper; the literal kind arrives in the (kind, payload) tuple built at each self._local_gate_update(...) call site, which is itself scanned
                state, kind, payload
            )
        self.write_gate.save_state(state)


def _local_gate_clear_claim(self, pr_key: str) -> None:
    self._local_gate_update(pr_key, dict(CLEARED_CLAIM))


def _local_gate_abort(
    self,
    pr_key: str,
    record: dict[str, Any],
    *,
    branch: str,
    reason: str,
) -> None:
    pid = record.get("local_suite_pid")
    if isinstance(pid, int) and pid > 0:
        self.write_gate.kill_process_tree(pid, record.get("local_suite_process_start_time"))
    self._local_gate_clear_claim(pr_key)
    self._local_gate_event(
        "local_merge_deferred",
        {
            "pr_number": int(pr_key),
            "issue_number": record.get("issue_number"),
            "detail": f"in-flight merge gate aborted: {reason}",
        },
    )


def _local_gate_live_runner_meta(
    self,
    paths: local_suite_runner.SuiteGatePaths,
) -> dict[str, Any] | None:
    meta = local_suite_runner.read_gate_pid(paths)
    if meta is None:
        return None
    pid = meta.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return None
    if not self.host.probe.is_alive(pid, meta.get("process_start_time")):
        return None
    return meta


def _local_gate_adopt(
    self,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
) -> bool:
    pr_number = int(pr_key)
    paths = local_suite_runner.suite_gate_paths(self.paths.dispatches, pr_number)
    meta = self._local_gate_live_runner_meta(paths)
    if meta is None:
        return False
    pid = meta["pid"]
    suite_argv = meta.get("suite_argv")
    self._local_gate_update(
        pr_key,
        claim_updates(
            GateClaim(
                pid=pid,
                process_start_time=meta.get("process_start_time"),
                started_at=meta.get("started_at"),
                log=str(paths.log),
                gate_dir=str(paths.gate_dir),
                head=meta.get("head_sha"),
                base_sha=meta.get("base_sha"),
                argv=tuple(suite_argv) if isinstance(suite_argv, (list, tuple)) else None,
            ),
            decode_gate(record).counters,
        ),
    )
    entry["outcome"] = "suite_running"
    entry["pid"] = pid
    entry["adopted"] = True
    return True


def _local_gate_poll(
    self,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    live_head: str,
    decision: dict[str, Any],
) -> bool:
    pr_number = int(pr_key)
    paths = local_suite_runner.suite_gate_paths(self.paths.dispatches, pr_number)
    gate_state = decode_gate(record)
    stored_argv = record.get("local_suite_argv")
    claim = gate_state.claim or GateClaim(
        pid=None,
        process_start_time=record.get("local_suite_process_start_time"),
        started_at=record.get("local_suite_started_at"),
        log=record.get("local_suite_log"),
        gate_dir=record.get("local_suite_gate_dir"),
        head=record.get("local_suite_head"),
        base_sha=record.get("local_suite_base_sha"),
        argv=tuple(stored_argv) if isinstance(stored_argv, (list, tuple)) else None,
    )
    gate_head = record.get("local_suite_head")

    facts = local_gate_gather.gather_claimed(
        pr_number=pr_number,
        claim=claim,
        counters=gate_state.counters,
        live_head=live_head,
        paths=paths,
        read_result=lambda: self._local_gate_read_current_result(paths, gate_head),
        dispatches_dir=self.paths.dispatches,
        state_file=self.paths.state_file,
        repo_root=self.repo_root,
        base_ref=base_ref,
        probe=self.host.probe,
        clock=self.host.clock,
    )
    step = decide_claim(facts)
    return local_gate_apply.apply_claim_step(
        self,
        pr_key=pr_key,
        record=record,
        entry=entry,
        branch=branch,
        base_ref=base_ref,
        decision=decision,
        facts=facts,
        step=step,
        paths=paths,
    )


def _local_gate_launch(
    self,
    *,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    decision: dict[str, Any],
    reason: str,
    counters: GateCounters,
) -> bool:
    pr_number = int(pr_key)
    issue_number = int(record.get("issue_number") or pr_number)
    argv = suite_command_argv(self.config.dispatch.test_command, self.repo_root)
    if argv is None:
        entry["outcome"] = "error"
        entry["detail"] = "no test command resolvable for full-suite gate"
        self._local_merge_error_escalate(
            pr_number,
            issue_number,
            branch,
            "no test command resolvable for the local full-suite gate",
        )
        return False

    worktree_path = ensure_branch_worktree(self.repo_root, branch, self._layout.worktrees)
    if worktree_path is None:
        return self._local_gate_attach_failed(pr_number, issue_number, entry, branch, reason)

    try:
        conflict = _merge_update_rework_branch(
            self.repo_root,
            worktree_path,
            branch,
            base_ref,
            self.config.dispatch.injected_paths,
            self.config.dispatch.materialize_dirs,
        )
    except Exception as exc:
        entry["outcome"] = "error"
        entry["detail"] = f"base sync merge failed: {exc}"
        self._local_merge_error_escalate(
            pr_number, issue_number, branch, f"base sync merge failed: {exc}"
        )
        return False
    if conflict is not None:
        entry["outcome"] = "conflict"
        entry["conflicted_paths"] = list(conflict.conflicted_files)
        entry["routed_to"] = self._local_route_merge_rework(
            pr_number,
            issue_number,
            record,
            decision,
            reason="merge_conflict",
            note=(
                f"Merging the base branch {base_ref!r} into {branch!r} "
                f"conflicted ({len(conflict.conflicted_files)} path(s)). "
                "Merge the base into your branch and resolve the conflicts. "
                "The code changes are already approved; do not re-litigate "
                "the review."
            ),
        )
        return False

    gate_head, gate_base = resolve_ref_sha_pair(self.repo_root, f"refs/heads/{branch}", base_ref)
    paths = local_suite_runner.suite_gate_paths(self.paths.dispatches, pr_number)

    selection = gate_selection(self.repo_root, argv, head=gate_head, base=gate_base)
    if selection.mode == DISABLED:
        self._local_gate_event(
            "local_suite_selection_disabled",
            {"pr_number": pr_number, "issue_number": issue_number, "detail": selection.detail},
        )
    elif selection.mode not in (SHADOW, ENFORCED):
        self._local_gate_event(
            "local_suite_selection_unavailable",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "reason": selection.mode,
                "detail": selection.detail,
            },
        )
    argv = list(selection.argv)

    record = record | counter_updates(counters)
    reused = self._local_gate_try_reuse(
        pr_key, record, entry, branch, base_ref, decision, argv, reason, gate_head, gate_base
    )
    if reused is not None:
        return reused

    gate_env = build_local_gate_env(self.config.test_slots, issue_number, self.config)
    launch = local_suite_runner.launch_suite_gate(
        worktree_path,
        argv,
        paths=paths,
        head_sha=gate_head or "",
        base_sha=gate_base,
        env=gate_env,
    )
    if not launch.ok:
        detail = f"suite runner failed to spawn: {launch.error}"
        entry["outcome"] = "error"
        entry["detail"] = detail
        self._local_merge_error_escalate(pr_number, issue_number, branch, detail)
        return False

    self._local_gate_update(
        pr_key,
        claim_updates(
            GateClaim(
                pid=launch.pid,
                process_start_time=launch.process_start_time,
                started_at=_wf.utc_now(),
                log=str(paths.log),
                gate_dir=str(paths.gate_dir),
                head=gate_head,
                base_sha=gate_base,
                argv=tuple(argv),
            ),
            counters,
        ),
        event=(
            "local_suite_launched",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "pid": launch.pid,
                "head_sha": gate_head,
                "base_sha": gate_base,
                "argv": list(argv),
                "selection": selection.mode,
                "log": str(paths.log),
                "reason": reason,
                "resync_count": counters.resync,
                "orphan_count": counters.orphan,
                "infra_relaunch_count": counters.infra,
            },
        ),
    )
    entry["outcome"] = "suite_launched"
    entry["pid"] = launch.pid
    entry["reason"] = reason
    entry["suite_log"] = str(paths.log)
    return True


def _local_merge_error_escalate(
    self,
    pr_number: int,
    issue_number: int,
    branch: str,
    detail: str,
    *,
    reason: str = "local_merge_error",
) -> None:
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = _wf._escalate_issue(
            state,
            issue_number,
            reason=reason,
            reason_class="mechanical",
            pr_number=pr_number,
        )
        state = self._record_event(
            state,
            "local_merge_failed",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "branch": branch,
                "reason": reason,
                "detail": _wf._truncate_for_event(detail),
            },
            level="error",
        )
        self.write_gate.save_state(state)
    self.write_gate.transition(
        self.gh,
        self.config.labels,
        issue_number,
        _wf._escalation_edge("escalated", "mechanical"),
    )
