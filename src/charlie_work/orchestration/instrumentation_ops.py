from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work import layout, queue_sync_coverage_cache, status_snapshot
from charlie_work.attachment_budget_prompt import (
    ATTACHMENT_BUDGET_CLAUSE as _ATTACHMENT_BUDGET_CLAUSE,
)
from charlie_work.attachment_contracts import baseline as attachment_baseline
from charlie_work.attachment_contracts import baseline_dir as attachment_baseline_dir
from charlie_work.instrumentation import (
    correlation_context,
    log_event,
    query_events,
    record_loop_pass,
)
from charlie_work.module_map import build_module_map
from charlie_work.pass_deadline import (
    PassDeadlineExceeded,
    set_pass_deadline_exceeded,
)
from charlie_work.preflight import PreflightPaths, emit_preflight_refusal
from charlie_work.queue_sync_coverage import _QueueSyncCoverageResult
from charlie_work.state import (
    DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS,
    ESCALATION_REASON_CLASS_BY_EVENT_KIND,
    SINK_STATUSES,
)
from charlie_work.supervise import orchestrator_root


def _backfill_missing_reason_classes(self, state: dict[str, Any]) -> dict[str, Any]:
    all_source_kinds: frozenset[str] = (
        frozenset(ESCALATION_REASON_CLASS_BY_EVENT_KIND)
        | DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS
    )
    for issue_key, issue in list(state.get("issues", {}).items()):
        if not isinstance(issue, dict):
            continue
        if issue.get("status") not in SINK_STATUSES:
            continue
        if "reason_class" in issue:
            continue
        if not issue_key.isdigit():
            continue
        issue_number = int(issue_key)

        events = query_events(
            self.paths.state_file,
            issue_number=issue_number,
        )
        escalation_events = [e for e in events if e["kind"] in all_source_kinds]
        if not escalation_events:
            continue
        latest = escalation_events[-1]
        reason_class = ESCALATION_REASON_CLASS_BY_EVENT_KIND.get(latest["kind"])
        if reason_class is None:
            continue

        issue = {
            **issue,
            "number": issue_number,
            "reason_class": reason_class,
        }
        state = {
            **state,
            "issues": {**state.get("issues", {}), issue_key: issue},
        }
        state = self.write_gate.record_event(
            state,
            "deescalation_reason_class_backfilled",
            {
                "issue_number": issue_number,
                "from_event_kind": latest["kind"],
                "from_event_ts": latest["ts"],
                "reason_class": reason_class,
            },
        )
    return state


def _build_module_map_value(self, issue_number: int) -> str:
    package_dir = self.repo_root / "src" / "charlie_work"
    src_root = self.repo_root / "src"
    try:
        return build_module_map(package_dir, src_root)
    except (OSError, SyntaxError, ValueError) as exc:
        log_event(
            self.paths.state_file,
            "worker_module_map_failed",
            {
                "issue_number": issue_number,
                "error": f"{type(exc).__name__}: {exc}",
            },
            repo=self.repo_root.name,
            level="warning",
        )
        return ""


def _build_attachment_budget_value(self, issue_number: int) -> str:
    marker_path = attachment_baseline_dir.find_baseline(self.repo_root)
    if marker_path is None:
        return ""
    try:
        attachment_baseline_dir.load(marker_path)
    except (attachment_baseline.TamperError, OSError, ValueError) as exc:
        log_event(
            self.paths.state_file,
            "worker_attachment_budget_failed",
            {
                "issue_number": issue_number,
                "error": str(exc),
            },
            repo=self.repo_root.name,
            level="warning",
        )
        return ""
    return _ATTACHMENT_BUDGET_CLAUSE


def _queue_sync_merge_covered(
    self,
    pr: dict[str, Any],
    reviewed_head_sha: str | None,
    live_head_sha: str | None,
    *,
    preloaded_cache: dict[str, str] | None = None,
) -> _QueueSyncCoverageResult:
    queue_bot_login = self.config.auto_merge.queue_bot_login
    cache_path = layout.queue_sync_coverage_cache_path(self.paths.root)
    pr_number = pr.get("number")
    cache_ready = (
        not self.dry_run
        and bool(queue_bot_login)
        and isinstance(pr_number, int)
        and not isinstance(pr_number, bool)
        and reviewed_head_sha
        and live_head_sha
    )
    if cache_ready and queue_sync_coverage_cache.is_covered_cached(
        cache_path,
        pr_number=pr_number,
        reviewed_head_sha=reviewed_head_sha,
        live_head_sha=live_head_sha,
        queue_bot_login=queue_bot_login,
        preloaded=preloaded_cache,
    ):
        return _QueueSyncCoverageResult(covered=True)
    result = _wf._queue_sync_merge_covered(
        self.gh,
        queue_bot_login,
        pr,
        reviewed_head_sha,
        live_head_sha,
    )
    if result.covered:
        log_event(
            self.paths.state_file,
            "unauthorized_merge_queue_sync_covered",
            {
                "pr": pr_number,
                "reviewed_head_sha": reviewed_head_sha,
                "live_head_sha": live_head_sha,
                "sync_parent": result.sync_parent,
                "pre_merge_base": result.pre_merge_base,
                "queue_bot_login": queue_bot_login,
            },
        )
        if cache_ready:
            queue_sync_coverage_cache.record_covered(
                cache_path,
                pr_number=pr_number,
                reviewed_head_sha=reviewed_head_sha,
                live_head_sha=live_head_sha,
                queue_bot_login=queue_bot_login,
            )
    return result


def _reconcile_stranded_verdicts(self) -> list[dict[str, Any]]:
    if self.dry_run:
        return []
    results: list[dict[str, Any]] = []
    state = _wf.load_state_locked(self.paths.state_file)
    for pr_key, pr_state in list(state.get("prs", {}).items()):
        if not isinstance(pr_state, dict) or not pr_key.isdigit():
            continue
        pr_status = pr_state.get("status")
        if pr_status in ("merged", "closed"):
            continue
        decision_path_str = pr_state.get("decision_path")
        if not decision_path_str:
            continue
        decision_path = Path(decision_path_str)
        if not decision_path.exists():
            continue
        try:
            with decision_path.open("r", encoding="utf-8") as handle:
                decision_data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(decision_data, dict):
            continue
        on_disk_decision = decision_data.get("decision")
        if on_disk_decision not in ("approved", "request_changes", "blocked"):
            continue
        on_disk_reviewed_head_sha = decision_data.get("reviewed_head_sha")
        recorded_decision = pr_state.get("decision")
        recorded_reviewed_head_sha = pr_state.get("reviewed_head_sha")
        if (
            recorded_decision in ("approved", "request_changes", "blocked")
            and recorded_decision == on_disk_decision
            and recorded_reviewed_head_sha == on_disk_reviewed_head_sha
        ):
            continue
        pr_number = int(pr_key)
        if pr_state.get("local"):
            record_result = self.record_local_review(
                pr_number,
                on_disk_decision,
                summary=decision_data.get("summary", ""),
                reviewed_head=decision_data.get("reviewed_head_sha"),
                required_changes=decision_data.get("required_changes"),
                verdict_provenance="stranded_reconciliation",
            )
        else:
            record_result = self.record_review(
                pr_number,
                on_disk_decision,
                summary=decision_data.get("summary", ""),
                reviewed_head=decision_data.get("reviewed_head_sha"),
                required_changes=decision_data.get("required_changes"),
                verdict_provenance="stranded_reconciliation",
            )
        entry: dict[str, Any] = {
            "pr_number": pr_number,
            "decision": on_disk_decision,
            "ok": record_result.ok,
            "message": record_result.message,
        }
        results.append(entry)
        if record_result.ok:
            log_event(
                self.paths.state_file,
                "review_verdict_reconciled",
                {
                    "pr_number": pr_number,
                    "issue_number": decision_data.get("issue_number"),
                    "decision": on_disk_decision,
                },
            )
        else:
            log_event(
                self.paths.state_file,
                "review_verdict_reconcile_failed",
                {
                    "pr_number": pr_number,
                    "decision": on_disk_decision,
                    "reason": record_result.message,
                },
                level="warning",
            )
    return results


def ensure_labels(self) -> CommandResult:
    try:
        result = self._ensure_labels_core()
    except Exception as exc:  # noqa: BLE001 — ensure must never block startup
        log_event(
            self.paths.state_file,
            "label_ensure_failed",
            {"error": f"{type(exc).__name__}: {exc}", "labels": list(self.config.labels.all)},
            repo=self.repo_root.name,
            level="error",
        )
        return CommandResult(
            False,
            f"label ensure error: {exc}",
            {"labels": list(self.config.labels.all), "missing": None},
        )
    missing = result.data.get("missing")
    if result.ok:
        log_event(
            self.paths.state_file,
            "label_ensure_ok",
            {"labels": result.data.get("labels", []), "missing": []},
            repo=self.repo_root.name,
            level="info",
        )
    elif missing is None:
        log_event(
            self.paths.state_file,
            "label_ensure_failed",
            {"message": result.message, "labels": result.data.get("labels", [])},
            repo=self.repo_root.name,
            level="error",
        )
    else:
        log_event(
            self.paths.state_file,
            "label_ensure_incomplete",
            {"missing": missing, "message": result.message},
            repo=self.repo_root.name,
            level="warning",
        )
    return result


def tripwire_status(self) -> CommandResult:
    state = _wf.load_state_locked(self.paths.state_file)

    detected = state.get(_wf.UNAUTHORIZED_MERGE_DETECTED_KEY)
    detected = detected if isinstance(detected, dict) else {}
    acked = state.get(_wf.UNAUTHORIZED_MERGE_ACK_KEY)
    acked = acked if isinstance(acked, dict) else {}
    baseline = state.get(_wf.UNAUTHORIZED_MERGE_BASELINE_KEY)
    baseline = baseline if isinstance(baseline, dict) else {}

    def _as_int(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    pending: list[dict[str, Any]] = []
    for raw_pr, detail in sorted(detected.items(), key=lambda kv: _as_int(kv[0]) or 0):
        if raw_pr in acked:
            continue
        entry = {"pr": _as_int(raw_pr)}
        if isinstance(detail, dict):
            entry.update(
                {
                    "detected_at": detail.get("detected_at"),
                    "issue": detail.get("issue"),
                    "head": detail.get("head"),
                    "decision": detail.get("decision"),
                    "review_dispatch_enabled": detail.get("review_dispatch_enabled"),
                }
            )
        pending.append(entry)

    armed_at = baseline.get("armed_at")
    skipped_window_start = armed_at if isinstance(armed_at, str) and armed_at else None
    skips = query_events(
        self.paths.state_file,
        kind="unauthorized_merge_check_skipped",
        since=skipped_window_start,
    )
    last_skip = skips[-1] if skips else None
    last_skip_payload = last_skip.get("payload") if isinstance(last_skip, dict) else None
    last_skipped_reason = (
        last_skip_payload.get("reason") if isinstance(last_skip_payload, dict) else None
    )

    if not baseline:
        message = "unauthorized-merge tripwire is NOT ARMED (no baseline recorded yet)"
    elif pending:
        message = (
            f"{len(pending)} pending unauthorized-merge finding(s) pinning ok=False: "
            + ", ".join(f"#{p['pr']}" for p in pending)
        )
    else:
        message = "no pending unauthorized-merge findings"

    if last_skip is not None:
        window = f" since {skipped_window_start}" if skipped_window_start else ""
        message += (
            f" (warning: the check did not run on {len(skips)} pass(es){window}; "
            f"most recent {last_skip['ts']})"
        )

    return CommandResult(
        True,
        message,
        {
            "armed_at": armed_at,
            "baselined_count": len(baseline.get("pre_existing_prs") or []),
            "pending": pending,
            "pending_count": len(pending),
            "acknowledged_count": len(acked),
            "detected_count": len(detected),
            "skipped_count": len(skips),
            "skipped_window_start": skipped_window_start,
            "last_skipped_at": last_skip["ts"] if last_skip else None,
            "last_skipped_reason": last_skipped_reason,
            "state_file": str(self.paths.state_file),
        },
    )


def _loop_impl(
    self,
    limit: int | None,
    *,
    merge: bool | None,
    now: datetime | None = None,
    deadline_exceeded: Callable[[], bool] | None = None,
) -> CommandResult:
    preflight_result = _wf.run_preflight(
        PreflightPaths(
            repo_root=self.repo_root,
            state_dir=self.paths.root,
            orchestrator_root=orchestrator_root(),
        ),
        self.config.runtime.preflight,
        now=now,
        config_sources=self.config.sources,
        known_config_mtimes=self._preflight_config_mtimes,
    )
    for check in preflight_result.non_fatal_failures:
        kind = (
            "preflight_config_stale" if check.name == "config_freshness" else "preflight_warning"
        )
        # write-gate-exempt(issue=1363): pass-level telemetry, must survive dry_run like siblings
        log_event(
            self.paths.state_file,
            kind,
            {"check": check.name, "detail": check.detail},
            repo=self.repo_root.name,
            level="warning",
        )
    if not preflight_result.ok:
        fatal_check = preflight_result.fatal_failures[0]
        emit_preflight_refusal(self.paths.state_file, fatal_check, repo=self.repo_root.name)
        return CommandResult(
            False,
            f"preflight refused pass: {fatal_check.name}: {fatal_check.detail}",
            {
                "pass_skipped": True,
                "reason": "preflight_refused",
                "check": fatal_check.name,
                "detail": fatal_check.detail,
            },
        )

    loop_start = time.monotonic()
    with correlation_context() as cid:
        start_ts = _wf.utc_now()
        log_event(
            self.paths.state_file,
            "loop_started",
            {"limit": limit, "merge": merge},
            repo=self.repo_root.name,
            correlation_id=cid,
        )
        record_loop_pass(self.paths.state_file, cid, start_ts)
        sink_before = _wf.sink_census(_wf.load_state_locked(self.paths.state_file))
        try:
            result = self._loop_body(
                limit, merge=merge, now=now, deadline_exceeded=deadline_exceeded
            )
        except PassDeadlineExceeded:
            result = CommandResult(
                True,
                "loop pass deferred: in-pass deadline reached",
                {"deadline_deferred": True},
            )
        finally:
            set_pass_deadline_exceeded(self.gh, None)
        elapsed = time.monotonic() - loop_start
        sink_after = _wf.sink_census(_wf.load_state_locked(self.paths.state_file))
        sink_arrivals = len(sink_after - sink_before)
        sink_population = len(sink_after)
        sink_clears = len(
            query_events(
                self.paths.state_file,
                kind="deescalation_cleared",
                correlation_id=cid,
            )
        )
        infra_blocked_this_pass = len(
            query_events(
                self.paths.state_file,
                kind="check_infra_blocked",
                correlation_id=cid,
            )
        )
        reviewed_this_pass = len(result.data.get("reviews", []))
        if reviewed_this_pass > 0 and infra_blocked_this_pass == 0:
            repo_key = str(self.repo_root)
            window = _wf._infra_blocked_window.get(repo_key)
            if window is not None and window.get("consecutive_passes", 0) > 0:
                _wf._infra_blocked_window[repo_key] = {
                    "consecutive_passes": 0,
                    "last_escalation": None,
                    "last_pass_cid": None,
                }
        try:
            self._maybe_emit_operator_queue_impact()
        except Exception as exc:  # noqa: BLE001 - containment is deliberate; see docstring
            # write-gate-exempt(issue=1768): sibling raw calls in _loop_impl are unconverted
            log_event(
                self.paths.state_file,
                "operator_queue_impact_check_failed",  # event-consumer: audit-only -- ad hoc containment record for issue #1768; the actionable behavior is this except block itself swallowing the exception so the pass survives, not a downstream reader of the event
                {"error": f"{type(exc).__name__}: {exc}"},
                repo=self.repo_root.name,
                correlation_id=cid,
                level="warning",
            )
        try:
            self._maybe_emit_parked_root_stall(result.data)
        except Exception as exc:  # noqa: BLE001 - containment is deliberate; see comment above
            # write-gate-exempt(issue=3838): sibling raw calls in _loop_impl are unconverted
            log_event(
                self.paths.state_file,
                "parked_root_stall_check_failed",  # event-consumer: audit-only -- containment record for issue #3838; the actionable behavior is the except block itself keeping the pass alive
                {"error": f"{type(exc).__name__}: {exc}"},
                repo=self.repo_root.name,
                correlation_id=cid,
                level="warning",
            )
        try:
            self._maybe_report_outbound_secret_refusals()
        except Exception as exc:  # noqa: BLE001 - containment is deliberate; see docstring
            # write-gate-exempt(issue=1505): sibling raw calls in _loop_impl are unconverted
            log_event(
                self.paths.state_file,
                "outbound_secret_refusal_report_failed",  # event-consumer: audit-only -- containment record for issue #1505; the actionable behavior is the except block itself keeping the pass alive
                {"error": f"{type(exc).__name__}: {exc}"},
                repo=self.repo_root.name,
                correlation_id=cid,
                level="warning",
            )
        log_event(
            self.paths.state_file,
            "loop_completed",
            {
                "ok": result.ok,
                "message": result.message,
                "elapsed_seconds": round(elapsed, 2),
                "error_count": len(result.data.get("errors", [])),
                **_wf.summarize_loop_errors(result.data.get("errors", [])),
                "sink_population": sink_population,
                "sink_arrivals": sink_arrivals,
                "sink_clears": sink_clears,
                "parked_prs": result.data.get("parked_prs", []),
                "parked_prs_count": len(result.data.get("parked_prs", [])),
            },
            repo=self.repo_root.name,
            correlation_id=cid,
        )
        record_loop_pass(
            self.paths.state_file,
            cid,
            start_ts,
            completed_at=_wf.utc_now(),
            ok=result.ok,
            elapsed_seconds=round(elapsed, 2),
            error_count=len(result.data.get("errors", [])),
            merge_count=len(result.data.get("merges", [])),
            review_count=len(result.data.get("reviews", [])),
            sink_population=sink_population,
            sink_arrivals=sink_arrivals,
            sink_clears=sink_clears,
        )
        if not self.dry_run:
            status_snapshot.write_status_snapshot(self)
        return result
