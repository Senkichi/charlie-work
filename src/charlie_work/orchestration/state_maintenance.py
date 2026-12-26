from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import charlie_work.host_routing as host_routing
import charlie_work.workflow as _wf

from ..outbound_body_guard import REFUSAL_EVENT_KIND

_BLOCKED_READY_ISSUE_NUMBERS_LIMIT = 50


def _maybe_probe_quota_recovery(self, *, now: datetime | None = None) -> None:
    if not self.config.quota_probe.enabled:
        return

    resolved_now = now if now is not None else self.host.clock.now()
    state_file = self.paths.state_file
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        if not _wf.is_quota_probe_actionable(state):
            if _wf.is_quota_probe_armed(state):
                state = _wf.disarm_quota_probe(state)
                _wf.save_state(state_file, state)
            return
        if not _wf.is_quota_probe_armed(state):
            next_probe_at = (
                (resolved_now + timedelta(minutes=self.config.quota_probe.interval_minutes))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            state = _wf.arm_quota_probe(state, next_probe_at)
            _wf.save_state(state_file, state)
            return
        if not _wf.is_quota_probe_due(state):
            return

    probe_ok = _wf.run_quota_probe(repo_root=self.repo_root, config=self.config)

    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        if not _wf.is_quota_probe_actionable(state):
            state = _wf.disarm_quota_probe(state)
            _wf.save_state(state_file, state)
            return
        if probe_ok:
            state = _wf.clear_quota_throttles(state)
            state = _wf.disarm_quota_probe(state)
            state = self._record_event(state, "quota_probe_succeeded", {})
        else:
            next_probe_at = (
                (resolved_now + timedelta(minutes=self.config.quota_probe.interval_minutes))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            state = _wf.arm_quota_probe(state, next_probe_at)
            state = _wf.defer_reviewer_probe_after(state, next_probe_at)
            state = self._record_event(state, "quota_probe_failed", {})
        _wf.save_state(state_file, state)


def _maybe_reclaim_worktrees(self, *, now: datetime | None = None) -> dict[str, Any] | None:
    if not self.config.worktree_reclamation.enabled:
        return None
    resolved_now = now if now is not None else self.host.clock.now()
    state_file = self.paths.state_file
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        if not _wf.is_worktree_reclamation_due(state):
            return None
        next_run_at = (
            (resolved_now + timedelta(minutes=self.config.worktree_reclamation.interval_minutes))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        state = _wf.schedule_worktree_reclamation(state, next_run_at)
        _wf.save_state(state_file, state)

    state = _wf.load_state_locked(state_file)
    result = _wf.merge_clean_results(
        [
            (
                root,
                _wf.clean_worktrees(
                    self.repo_root, root, state, self.config, self.gh, dry_run=self.dry_run
                ),
            )
            for root in self._layout.sweep_roots()
        ]
    )
    orphans = result.data.get("orphans", {})
    skipped_full = result.data.get("skipped", [])
    summary = {
        "dry_run": self.dry_run,
        "ok": result.ok,
        "removed": len(result.data.get("removed", [])),
        "planned": len(result.data.get("planned", [])),
        "skipped_count": len(skipped_full),
        "failed": len(result.data.get("failed", [])),
        "orphans_removed": len(orphans.get("removed", [])),
        "orphans_planned": len(orphans.get("planned", [])),
        "orphans_failed": len(orphans.get("failed", [])),
        "message": result.message,
        "skipped_examples": skipped_full[: _wf._MAX_SKIPPED_WORKTREE_EXAMPLES],
        "worktrees_registered": result.data.get("worktrees_registered", 0),
        "worktrees_out_of_scope": result.data.get("worktrees_out_of_scope", 0),
    }
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        state = self._record_event(state, "worktrees_reclaimed", summary)
        _wf.save_state(state_file, state)
    return summary


def _maybe_emit_operator_queue_impact(self) -> None:
    if self.dry_run:
        return
    threshold = self.config.deescalation.operator_queue_depth_threshold
    if threshold <= 0:
        return

    state_file = self.paths.state_file
    review_interval = self.config.deescalation.operator_queue_review_interval_minutes
    fire_payload: dict[str, Any] | None = None
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        if review_interval > 0 and not _wf.is_operator_queue_review_due(state):
            return

        roots = _wf.sink_census(state)
        if not roots:
            cleared = _wf.clear_operator_queue_impact_baseline(state)
            if cleared is not state:
                self.write_gate.save_state(cleared)
            return

        state_issues = state.get("issues", {})
        root_ages = [
            _wf.age_days_since(state_issues.get(str(root), {}).get("terminal_since"))
            for root in roots
            if isinstance(state_issues.get(str(root)), dict)
        ]
        known_ages = [age for age in root_ages if age is not None]
        oldest_root_age_days = max(known_ages) if known_ages else None

        impact = _wf.compute_operator_queue_impact(
            self.gh,
            self.config,
            roots,
            oldest_root_age_days=oldest_root_age_days,
        )
        now = self.host.clock.now()

        if review_interval > 0:
            next_review_at = (
                (now + timedelta(minutes=review_interval))
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            state = _wf.arm_operator_queue_review(state, next_review_at)

        if not impact.observed:
            if review_interval > 0:
                self.write_gate.save_state(state)
            return

        over_threshold = impact.blocked_ready_count > threshold
        age_bucket = _wf.age_bucket_label(oldest_root_age_days)
        current_signature = _wf.operator_queue_impact_signature(
            root_issue_numbers=sorted(roots),
            over_threshold=over_threshold,
            age_bucket=age_bucket,
        )
        baseline = _wf.operator_queue_impact_baseline(state)
        qualifies = over_threshold or impact.blocked_ready_count > 0
        if not _wf.should_fire_operator_queue_impact(
            baseline, current_signature, now=now, qualifies=qualifies
        ):
            if review_interval > 0:
                self.write_gate.save_state(state)
            return

        alerted_at = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        state = _wf.record_operator_queue_impact_signature(
            state,
            root_issue_numbers=sorted(roots),
            over_threshold=over_threshold,
            age_bucket=age_bucket,
            alerted_at=alerted_at,
        )
        all_blocked_ready = list(impact.blocked_ready_issue_numbers)
        bounded_blocked_ready = all_blocked_ready[:_BLOCKED_READY_ISSUE_NUMBERS_LIMIT]
        blocked_ready_truncated = len(all_blocked_ready) - len(bounded_blocked_ready)
        state = self._record_event(
            state,
            "operator_queue_impact",
            {
                "root_issue_numbers": sorted(roots),
                "blocked_ready_count": impact.blocked_ready_count,
                "blocked_ready_issue_numbers": bounded_blocked_ready,
                "blocked_ready_truncated": blocked_ready_truncated,
                "oldest_root_age_days": oldest_root_age_days,
                "threshold": threshold,
            },
        )
        fire_payload = {
            "root_issue_numbers": sorted(roots),
            "blocked_ready_count": impact.blocked_ready_count,
            "blocked_ready_issue_numbers": bounded_blocked_ready,
            "blocked_ready_truncated": blocked_ready_truncated,
            "oldest_root_age_days": oldest_root_age_days,
        }
        self.write_gate.save_state(state)

    if fire_payload is not None and self.config.notify.enabled:
        blocked_issues_text = "".join(
            [
                str(fire_payload["blocked_ready_issue_numbers"]),
                f" (+{fire_payload['blocked_ready_truncated']} more)"
                if fire_payload["blocked_ready_truncated"]
                else "",
            ]
        )
        _wf.emit_digest(
            self._layout.notify,
            _wf.AttentionDigest(
                generated_at=_wf.utc_now(),
                repo=self.repo_root.name,
                transitions=(
                    _wf.AttentionEntry(
                        issue_number=0,
                        adapter_kind="operator_queue",
                        health="OPERATOR_QUEUE_IMPACT",
                        previous_health=None,
                        last_log_line=(
                            f"blocked_ready={fire_payload['blocked_ready_count']} "
                            f"roots={fire_payload['root_issue_numbers']} "
                            f"blocked_issues={blocked_issues_text} "
                            f"oldest_age_days={fire_payload['oldest_root_age_days']}"
                        ),
                        pid=None,
                        terminal_tool=None,
                        terminal_reason="operator-queue impact changed materially",
                    ),
                ),
            ),
        )


def _is_dispatchable(
    self,
    issue: dict[str, Any],
    operator_claimed: set[int] | None = None,
) -> bool:
    if str(issue.get("state") or "OPEN").upper() != "OPEN":
        return False
    names = _wf.label_names(issue)
    if self.config.labels.ready not in names:
        return False
    if names & self.config.labels.terminal:
        return False
    if names & self.config.labels.active:
        return False
    if not host_routing.owned_here(names, self.config):
        return False
    if operator_claimed is None:
        state = _wf.load_state_locked(self.paths.state_file)
        operator_claimed = _wf.operator_claimed_issues(state)
    return int(issue["number"]) not in operator_claimed


def _mark_foreign_issue_ref(self, pr_number: int, issue_number: int, reason: str) -> bool:
    confirm_passes = self.config.review.foreign_issue_ref_confirm_passes
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        marker = pr_state.get("foreign_issue_ref") or {}
        same_issue = marker.get("issue") == issue_number
        prev_conf = marker.get("confirmations")
        if same_issue and prev_conf is None:
            new_conf = confirm_passes
            emit = False
        elif same_issue:
            new_conf = prev_conf + 1
            emit = new_conf >= confirm_passes and prev_conf < confirm_passes
        else:
            new_conf = 1
            emit = new_conf >= confirm_passes
        detected_at = marker.get("detected_at") or _wf.utc_now()
        state["prs"][str(pr_number)] = {
            **pr_state,
            "number": pr_number,
            "foreign_issue_ref": {
                "issue": issue_number,
                "detected_at": detected_at,
                "reason": reason,
                "confirmations": new_conf,
            },
        }
        _wf.save_state(self.paths.state_file, state)
    return emit


def _maybe_report_outbound_secret_refusals(self) -> None:
    if self.dry_run:
        return
    state_file = self.paths.state_file
    events = _wf.query_events(state_file, kind=REFUSAL_EVENT_KIND)
    if not events:
        return
    with _wf.state_lock(state_file):
        state = _wf.load_state(state_file)
        try:
            surfaced = int(state.get("outbound_secret_refusals_surfaced") or 0)
        except (TypeError, ValueError):
            surfaced = 0
        if surfaced >= len(events):
            return
        new_events = events[surfaced:]

        surfaces = sorted(
            {str((e.get("payload") or {}).get("surface")) for e in new_events} - {"None"}
        )
        rule_ids = sorted(
            {rid for e in new_events for rid in ((e.get("payload") or {}).get("rule_ids") or [])}
        )
        refs = sorted(
            {
                int(n)
                for e in new_events
                for n in (e.get("issue_number"), e.get("pr_number"))
                if isinstance(n, int) and not isinstance(n, bool)
            }
        )
        refs_text = str(refs[:10]) + (f" (+{len(refs) - 10} more)" if len(refs) > 10 else "")
        if self.config.notify.enabled:
            _wf.emit_digest(
                self._layout.notify,
                _wf.AttentionDigest(
                    generated_at=_wf.utc_now(),
                    repo=self.repo_root.name,
                    transitions=(
                        _wf.AttentionEntry(
                            issue_number=refs[0] if refs else 0,
                            adapter_kind="outbound_body_guard",
                            health="OUTBOUND_BODY_SECRET_REFUSED",
                            previous_health=None,
                            last_log_line=(
                                f"{len(new_events)} refused outbound body write(s): "
                                f"surfaces={surfaces} rules={rule_ids} refs={refs_text} "
                                f"-- credential material never left the process; "
                                f"rotate it and find the source (query events.db "
                                f"for outbound_body_secret_refused)"
                            ),
                            pid=None,
                            terminal_tool=None,
                            terminal_reason="outbound body write refused on credential-pattern match",
                        ),
                    ),
                ),
            )
        state["outbound_secret_refusals_surfaced"] = len(events)
        self.write_gate.save_state(state)
