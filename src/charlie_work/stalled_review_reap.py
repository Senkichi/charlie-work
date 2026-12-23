from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from . import layout
from . import opencode_log
from . import paths as _paths
from .config import OrchestratorConfig
from .github import GitHubLike
from . import host as _host
from .instrumentation import log_event
from .review_claim import ClaimPolicy, DeathCause, ReviewerDied, WentStale, reap_view, step
from .review_decision import resolve_decision_payload
from .state import (
    _REVIEW_STALE_CLAIM_TIMEOUT_MINUTES,
    is_claim_stale,
    load_state,
    load_state_locked,
    reviewer_quota_last_probe_cleared_at,
    set_reviewer_quota_exhausted,
    state_lock,
    utc_now,
    without_review_dispatch_claim,
)
from .throttle_signatures import (
    match_quota_tail,
    match_throttle_tail,
    parse_reset_clock_time,
)
from .adapter_fate_profile import profile_for
from .review_harness_auth import apply_harness_auth_failure, session_harness_auth_evidence
from .review_provider_outage import apply_provider_api_error, session_api_error_status
from .role_quota_ledger import (
    record_view as _ledger_record,
    role_key_for_view,
)
from .worker import _alive_review_worker_issue_numbers, iter_workers
from .worktree import remove_review_checkout, review_checkout_kwargs
from .write_gate import WriteGate, require_write_gate


def _remove_review_checkout_with_warning(
    state: dict[str, Any],
    repo_root: Path,
    reviews_dir: Path,
    pr_number: int,
    write_gate: WriteGate,
    *,
    state_file: Path | None = None,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    write_gate = require_write_gate(write_gate)
    kw = review_checkout_kwargs(reviews_dir, review_checkouts, legacy_review_checkouts)
    removed = remove_review_checkout(repo_root, pr_number, reviews_dir=reviews_dir, **kw)
    pr_key = str(pr_number)
    prs = state.get("prs")
    if not isinstance(prs, dict):
        prs = {}
    pr_state = prs.get(pr_key)
    if not isinstance(pr_state, dict):
        pr_state = {}

    if removed:
        if pr_state.get("review_checkout_removal_warned"):
            state = {
                **state,
                "prs": {**prs, pr_key: {**pr_state, "review_checkout_removal_warned": None}},
            }
        return state, True

    if not pr_state.get("review_checkout_removal_warned"):
        state = {
            **state,
            "prs": {**prs, pr_key: {**pr_state, "review_checkout_removal_warned": True}},
        }
        state = write_gate.append_event(
            state,
            "review_checkout_removal_failed",
            {"pr_number": pr_number, "reviews_dir": str(reviews_dir)},
        )
    return state, False


def _set_reviewer_quota_exhausted_with_backoff(
    state: dict[str, Any],
    config: OrchestratorConfig,
    now_dt: datetime,
    *,
    reset_at: datetime | None = None,
    adapter_kind: str | None = None,
    harness: str | None = None,
    model: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    rd = config.review_dispatch
    quota = state.get("reviewer_quota") or {}
    consecutive_failures = int(quota.get("consecutive_probe_failures", 0)) + 1
    interval_minutes = rd.quota_probe_interval_minutes * (2 ** (consecutive_failures - 1))
    if rd.quota_probe_max_interval_minutes > 0:
        interval_minutes = min(interval_minutes, rd.quota_probe_max_interval_minutes)
    if reset_at is not None:
        throttled_dt = reset_at + timedelta(seconds=config.runtime.throttle_resume_margin_s)
    else:
        throttled_dt = now_dt + timedelta(hours=rd.quota_reset_hours)
    throttled_until = throttled_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    probe_after = (
        (now_dt + timedelta(minutes=interval_minutes))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    state = set_reviewer_quota_exhausted(
        state, throttled_until=throttled_until, probe_after=probe_after
    )
    quota_record = {
        **state["reviewer_quota"],
        "reason": "quota_exhausted",
        "adapter_kind": adapter_kind,
        "harness": harness,
        "model": model,
        "consecutive_probe_failures": consecutive_failures,
        "reset_at": (
            reset_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            if reset_at is not None
            else None
        ),
    }
    state = {**state, "reviewer_quota": quota_record}
    return state, quota_record


def _merge_on_write_save(
    state_file: Path,
    state: dict[str, Any],
    write_gate: WriteGate,
    *,
    snapshot_prs: dict[str, Any],
    snapshot_reviewer_quota: Any,
    snapshot_events: list[dict[str, Any]],
    event_ring_cap: int,
) -> None:
    write_gate = require_write_gate(write_gate)
    with state_lock(state_file):
        fresh = load_state(state_file)
        fresh_prs = dict(fresh.get("prs") or {})
        for pr_key, new_entry in (state.get("prs") or {}).items():
            if not isinstance(new_entry, dict):
                fresh_prs[pr_key] = new_entry
                continue
            if new_entry == snapshot_prs.get(pr_key):
                continue
            snapshot_entry = snapshot_prs.get(pr_key) or {}
            overrides = {
                field: value
                for field, value in new_entry.items()
                if value != snapshot_entry.get(field)
            }
            fresh_entry = fresh_prs.get(pr_key)
            fresh_prs[pr_key] = {
                **(fresh_entry if isinstance(fresh_entry, dict) else {}),
                **overrides,
            }
        merged: dict[str, Any] = dict(fresh)
        merged["prs"] = fresh_prs
        if state.get("reviewer_quota") != snapshot_reviewer_quota:
            merged["reviewer_quota"] = state["reviewer_quota"]
        snapshot_event_ids = {id(e) for e in snapshot_events}
        sweep_appended_events = [
            e for e in (state.get("events") or []) if id(e) not in snapshot_event_ids
        ]
        if sweep_appended_events:
            ring = list(fresh.get("events") or []) + sweep_appended_events
            if len(ring) > event_ring_cap:
                ring = ring[-event_ring_cap:]
            merged["events"] = ring
        write_gate.save_state(merged)


class _ThrottleClassification(Enum):
    THROTTLED = "throttled"
    NOT_THROTTLED = "not_throttled"
    UNDETERMINED = "undetermined"
    PROVIDER_API_ERROR = "provider_api_error"
    HARNESS_AUTH = "harness_auth"


def _detect_and_handle_stalled_reviews(
    reviews_dir: Path,
    state_file: Path,
    config: OrchestratorConfig,
    repo_root: Path,
    write_gate: WriteGate,
    *,
    now: datetime | None = None,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> list[dict[str, Any]]:
    write_gate = require_write_gate(write_gate)
    resolved_now = now if now is not None else datetime.now(UTC)
    policy = ClaimPolicy.from_config(config.review_dispatch)
    kw = review_checkout_kwargs(reviews_dir, review_checkouts, legacy_review_checkouts)
    stalled: list[dict[str, Any]] = []
    sweep_events: list[tuple[str, dict[str, Any]]] = []
    state = load_state_locked(state_file)
    snapshot_prs = dict(state.get("prs") or {})
    snapshot_reviewer_quota = state.get("reviewer_quota")
    snapshot_events = list(state.get("events") or [])
    changed = False
    seen_pr_keys: set[str] = set()
    fresh_sidecar_pr_keys: set[str] = set()
    throttle_backoff_applied = False

    for w in iter_workers(reviews_dir):
        pr_key = str(w.issue_number)
        if w.is_alive():
            fresh_sidecar_pr_keys.add(pr_key)
            continue
        if not is_claim_stale(
            w.started_at, timeout_minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES, now=now
        ):
            fresh_sidecar_pr_keys.add(pr_key)
            continue

        seen_pr_keys.add(pr_key)
        pr_state = state["prs"].get(pr_key, {})
        status = pr_state.get("review_dispatch_status")
        if status in ("review_dispatch_completed", "review_dispatch_failed"):
            w.reap_sidecar(reviews_dir)
            continue
        if status is None and pr_state.get("status") in ("merged", "closed"):
            w.reap_sidecar(reviews_dir)
            continue

        classification = _ThrottleClassification.NOT_THROTTLED
        log_mtime_dt: datetime | None = None
        api_error_status: int | None = None
        reset_at: datetime | None = None
        harness_evidence: str | None = None
        log_read_ok = False
        profile = profile_for(w.adapter_kind)
        try:
            log_file = Path(w.log_path)
            log_text = log_file.read_text(encoding="utf-8", errors="replace")
            log_read_ok = True
            try:
                log_mtime_dt = datetime.fromtimestamp(log_file.stat().st_mtime, tz=UTC)
            except OSError:
                log_mtime_dt = None
        except OSError:
            log_text = ""
            log_read_ok = False
        if not log_read_ok or not log_text:
            classification = _ThrottleClassification.UNDETERMINED
        else:
            harness_evidence = session_harness_auth_evidence(
                profile, log_text, enabled=config.fleet.harness_auth_block_enabled
            )
            surface = log_text
            if profile is not None and profile.log_digest is not None:
                digest = profile.log_digest(log_text)
                surface = digest or (
                    "" if opencode_log.carries_work_output(log_text) else log_text
                )
            tail = surface[-2048:] if len(surface) > 2048 else surface
            matched = match_throttle_tail(tail, config.runtime.throttle_error_markers)[0] or (
                match_quota_tail(tail, config.runtime.quota_error_markers)
            )
            classification = (
                _ThrottleClassification.THROTTLED
                if matched
                else _ThrottleClassification.NOT_THROTTLED
            )
            if harness_evidence is not None:
                classification = _ThrottleClassification.HARNESS_AUTH
            if classification is _ThrottleClassification.NOT_THROTTLED:
                api_error_status = session_api_error_status(log_file)
                if api_error_status is not None:
                    classification = _ThrottleClassification.PROVIDER_API_ERROR
            if (
                classification is _ThrottleClassification.THROTTLED
                and not throttle_backoff_applied
            ):
                if profile is not None and profile.quota_reset is not None:
                    reset_delta = profile.quota_reset(tail)
                    reset_at = resolved_now + reset_delta if reset_delta is not None else None
                if reset_at is None:
                    reset_at = parse_reset_clock_time(tail, resolved_now)

        if classification is _ThrottleClassification.HARNESS_AUTH:
            harness = (
                profile.harness if profile is not None else role_key_for_view(reviews_dir, w)[0]
            )
            state, event_payload, stalled_entry = apply_harness_auth_failure(
                state,
                pr_key,
                worker=w,
                harness=harness,
                evidence=harness_evidence or "",
                repo=repo_root.name,
                write_gate=write_gate,
            )
            changed = True
            stalled.append(stalled_entry)
            remove_review_checkout(repo_root, w.issue_number, reviews_dir=reviews_dir, **kw)
            w.reap_sidecar(reviews_dir)
            continue

        if classification is _ThrottleClassification.THROTTLED:
            probe_cleared_at = reviewer_quota_last_probe_cleared_at(state)
            backoff_suppressed = False
            if probe_cleared_at and log_mtime_dt is not None:
                try:
                    cleared_dt = datetime.fromisoformat(probe_cleared_at.replace("Z", "+00:00"))
                    if cleared_dt.tzinfo is None:
                        cleared_dt = cleared_dt.replace(tzinfo=UTC)
                    backoff_suppressed = cleared_dt > log_mtime_dt
                except (ValueError, TypeError):
                    backoff_suppressed = False
            if backoff_suppressed:
                throttled_until = None
            else:
                if not throttle_backoff_applied:
                    now_dt = resolved_now
                    harness, model = role_key_for_view(reviews_dir, w)
                    state, quota_record = _set_reviewer_quota_exhausted_with_backoff(
                        state,
                        config,
                        now_dt,
                        reset_at=reset_at,
                        adapter_kind=w.adapter_kind,
                        harness=harness,
                        model=model,
                    )
                    throttle_backoff_applied = True
                    state = write_gate.append_event(
                        state,
                        "review_quota_exhausted",
                        {
                            "throttled_until": quota_record.get("throttled_until"),
                            "probe_after": quota_record.get("probe_after"),
                            "reset_at": quota_record.get("reset_at"),
                            "consecutive_probe_failures": quota_record.get(
                                "consecutive_probe_failures"
                            ),
                            "source": "stalled_review_sweep",
                        },
                    )
                throttled_until = state.get("reviewer_quota", {}).get("throttled_until")
                _ledger_record(reviews_dir, w, throttled_until, "stalled_review_sweep", write_gate)
            change = step(
                pr_state,
                ReviewerDied(DeathCause(classification.value), failed_at=w.started_at),
                policy,
            )
            record = change.over(pr_state)
            if change.counted:
                record["number"] = w.issue_number
            state["prs"][pr_key] = record
            event_payload = {
                "pr_number": w.issue_number,
                "pid": w.pid,
                "started_at": w.started_at,
                "reason": change.reason,
                "throttled_until": throttled_until,
                "backoff_suppressed": backoff_suppressed,
            }
            state = write_gate.append_event(
                state,
                "review_dispatch_stalled",
                event_payload,
                level=_classify_review_dispatch_stalled_level(event_payload),
            )
            changed = True
            stalled.append(
                {
                    "pr": w.issue_number,
                    "pid": w.pid,
                    "started_at": w.started_at,
                    "reason": event_payload["reason"],
                }
            )
            remove_review_checkout(repo_root, w.issue_number, reviews_dir=reviews_dir, **kw)
            w.reap_sidecar(reviews_dir)
            continue

        if (
            classification is _ThrottleClassification.PROVIDER_API_ERROR
            and config.review_dispatch.max_consecutive_review_api_errors > 0
        ):
            harness, model = role_key_for_view(reviews_dir, w)
            state, event_payload, throttle_backoff_applied = apply_provider_api_error(
                state,
                pr_key,
                worker=w,
                config=config,
                write_gate=write_gate,
                api_error_status=api_error_status,
                log_mtime_dt=log_mtime_dt,
                arm_backoff=lambda st: _set_reviewer_quota_exhausted_with_backoff(
                    st,
                    config,
                    resolved_now,
                    adapter_kind=w.adapter_kind,
                    harness=harness,
                    model=model,
                ),
                backoff_armed=throttle_backoff_applied,
            )
            state = write_gate.append_event(
                state,
                "review_dispatch_stalled",
                event_payload,
                level=_classify_review_dispatch_stalled_level(event_payload),
            )
            changed = True
            stalled.append(
                {
                    "pr": w.issue_number,
                    "pid": w.pid,
                    "started_at": w.started_at,
                    "reason": event_payload["reason"],
                }
            )
            remove_review_checkout(repo_root, w.issue_number, reviews_dir=reviews_dir, **kw)
            w.reap_sidecar(reviews_dir)
            continue

        if classification is _ThrottleClassification.UNDETERMINED:
            change = step(
                pr_state,
                ReviewerDied(DeathCause(classification.value), failed_at=w.started_at),
                policy,
            )
            record = change.over(pr_state)
            if change.counted:
                record["number"] = w.issue_number
            state["prs"][pr_key] = record
            event_payload = {
                "pr_number": w.issue_number,
                "pid": w.pid,
                "started_at": w.started_at,
                "reason": change.reason,
                "streak": change.streak,
            }
            state = write_gate.append_event(
                state,
                "review_dispatch_stalled",
                event_payload,
                level=_classify_review_dispatch_stalled_level(event_payload),
            )
            changed = True
            stalled.append(
                {
                    "pr": w.issue_number,
                    "pid": w.pid,
                    "started_at": w.started_at,
                    "reason": event_payload["reason"],
                }
            )
            remove_review_checkout(repo_root, w.issue_number, reviews_dir=reviews_dir, **kw)
            w.reap_sidecar(reviews_dir)
            continue

        change = step(
            pr_state,
            ReviewerDied(DeathCause(classification.value), failed_at=w.started_at),
            policy,
        )
        record = change.over(pr_state)
        if change.counted:
            record["number"] = w.issue_number
        state["prs"][pr_key] = record
        sweep_events.append(
            (
                "review_dispatch_stalled",
                {
                    "pr_number": w.issue_number,
                    "pid": w.pid,
                    "started_at": w.started_at,
                },
            )
        )
        changed = True
        stalled.append({"pr": w.issue_number, "pid": w.pid, "started_at": w.started_at})
        state, _ = _remove_review_checkout_with_warning(
            state,
            repo_root,
            reviews_dir,
            w.issue_number,
            write_gate=write_gate,
            state_file=state_file,
            **kw,
        )
        w.reap_sidecar(reviews_dir)

    for pr_key, pr_state in list(state.get("prs", {}).items()):
        if pr_key in seen_pr_keys or not isinstance(pr_state, dict):
            continue

        status = pr_state.get("review_dispatch_status")
        if status == "review_dispatch_pending":
            view = reap_view(
                pr_state,
                now=now,
                is_alive=lambda: False,
                sidecar_fresh=False,
            )
            if view is not None and view.would_reap:
                pending_at = view.claim_at
                state["prs"][pr_key] = step(
                    pr_state,
                    WentStale(view.stage, failed_at=view.claim_at),
                ).over(pr_state)
                sweep_events.append(
                    (
                        "review_dispatch_stalled",
                        {
                            "pr_number": int(pr_key) if pr_key.isdigit() else None,
                            "status": "pending",
                            "pending_at": pending_at,
                        },
                    )
                )
                changed = True
                stalled.append(
                    {
                        "pr": int(pr_key) if pr_key.isdigit() else None,
                        "pending_at": pending_at,
                    }
                )
                if pr_key.isdigit():
                    state, _ = _remove_review_checkout_with_warning(
                        state,
                        repo_root,
                        reviews_dir,
                        int(pr_key),
                        write_gate=write_gate,
                        state_file=state_file,
                        **kw,
                    )

        elif status == "review_dispatch_dispatched":
            reviewer_pid = pr_state.get("reviewer_pid")
            process_start_time = pr_state.get("reviewer_process_start_time")
            view = reap_view(
                pr_state,
                now=now,
                is_alive=lambda: (
                    reviewer_pid is not None
                    and _host.current().probe.is_alive(reviewer_pid, process_start_time)
                ),
                sidecar_fresh=pr_key in fresh_sidecar_pr_keys,
            )
            if view is not None and view.would_reap:
                dispatched_at = view.claim_at
                state["prs"][pr_key] = step(
                    pr_state,
                    WentStale(view.stage, failed_at=view.claim_at),
                ).over(pr_state)
                sweep_events.append(
                    (
                        "review_dispatch_stalled",
                        {
                            "pr_number": int(pr_key) if pr_key.isdigit() else None,
                            "status": "dispatched",
                            "dispatched_at": dispatched_at,
                        },
                    )
                )
                changed = True
                stalled.append(
                    {
                        "pr": int(pr_key) if pr_key.isdigit() else None,
                        "dispatched_at": dispatched_at,
                    }
                )
                if pr_key.isdigit():
                    state, _ = _remove_review_checkout_with_warning(
                        state,
                        repo_root,
                        reviews_dir,
                        int(pr_key),
                        write_gate=write_gate,
                        state_file=state_file,
                        **kw,
                    )

        elif status is None and pr_state.get("status") == "reviewing":
            prompt_path_str = pr_state.get("prompt_path")
            if not prompt_path_str:
                # write-gate-exempt(issue=1264): R4/#708 skip must stay observable under dry_run
                log_event(
                    state_file,
                    "review_stale_claim_recovery_skipped",
                    {
                        "pr_number": int(pr_key) if pr_key.isdigit() else None,
                        "reason": "prompt_path missing from state",
                    },
                    level="warning",
                )
                continue
            prompt_path = Path(prompt_path_str)
            if not prompt_path.exists():
                # write-gate-exempt(issue=1264): R4/#708 skip must stay observable under dry_run
                log_event(
                    state_file,
                    "review_stale_claim_recovery_skipped",
                    {
                        "pr_number": int(pr_key) if pr_key.isdigit() else None,
                        "reason": "prompt_path file does not exist on disk",
                        "prompt_path": prompt_path_str,
                    },
                    level="warning",
                )
                continue

            decision_value: str | None = "missing"
            if pr_key.isdigit():
                pr_dir = state_file.parent / layout.PRS_DIRNAME / f"pr-{pr_key}"
                decision_value = resolve_decision_payload(pr_dir).get("decision")
            if decision_value not in ("pending", "missing", "invalid", None):
                # write-gate-exempt(issue=1264): R4/#734 skip must stay observable under dry_run
                log_event(
                    state_file,
                    "review_stale_claim_recovery_skipped",
                    {
                        "pr_number": int(pr_key) if pr_key.isdigit() else None,
                        "reason": "decision_already_recorded",
                        "decision": decision_value,
                    },
                    level="warning",
                )
                continue

            prompt_mtime = prompt_path.stat().st_mtime
            packet_age = (
                datetime.fromtimestamp(prompt_mtime, tz=UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            if not is_claim_stale(
                packet_age, timeout_minutes=_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES, now=now
            ):
                # write-gate-exempt(issue=1264): R4/#734 skip must stay observable under dry_run
                log_event(
                    state_file,
                    "review_stale_claim_recovery_skipped",
                    {
                        "pr_number": int(pr_key) if pr_key.isdigit() else None,
                        "reason": "packet_not_stale",
                        "packet_age": packet_age,
                    },
                    level="info",
                )
                continue

            record = step(pr_state, WentStale("unclaimed", failed_at=packet_age)).over(pr_state)
            record["number"] = int(pr_key) if pr_key.isdigit() else pr_state.get("number")
            state["prs"][pr_key] = record
            unclaimed_payload = {
                "pr_number": int(pr_key) if pr_key.isdigit() else None,
                "status": "unclaimed",
                "prompt_mtime": packet_age,
            }
            state = write_gate.append_event(
                state,
                "review_dispatch_stalled",
                unclaimed_payload,
                level="warning",
            )
            changed = True
            stalled.append(
                {
                    "pr": int(pr_key) if pr_key.isdigit() else None,
                    "prompt_mtime": packet_age,
                }
            )
            if pr_key.isdigit():
                state, _ = _remove_review_checkout_with_warning(
                    state,
                    repo_root,
                    reviews_dir,
                    int(pr_key),
                    write_gate=write_gate,
                    state_file=state_file,
                    **kw,
                )

    if changed:
        state = _append_sweep_events(
            state,
            sweep_events,
            max_size=config.runtime.event_ring_size,
            state_file=state_file,
            write_gate=write_gate,
        )
        _merge_on_write_save(
            state_file,
            state,
            write_gate=write_gate,
            snapshot_prs=snapshot_prs,
            snapshot_reviewer_quota=snapshot_reviewer_quota,
            snapshot_events=snapshot_events,
            event_ring_cap=config.runtime.event_ring_size,
        )

    return stalled


def _reap_review_sidecar(reviews_dir: Path, pr_number: int) -> None:
    for w in iter_workers(reviews_dir):
        if w.issue_number == pr_number and not w.is_alive():
            w.reap_sidecar(reviews_dir)


def _reap_completed_review_checkouts(
    repo_root: Path,
    reviews_dir: Path,
    state_file: Path,
    *,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> list[int]:
    state = load_state_locked(state_file)
    completed_prs = {
        int(pr_key)
        for pr_key, entry in state.get("prs", {}).items()
        if isinstance(entry, dict)
        and entry.get("review_dispatch_status") == "review_dispatch_completed"
        and pr_key.isdigit()
    }
    if not completed_prs:
        return []

    alive_pr_numbers = _alive_review_worker_issue_numbers(reviews_dir)
    kw = review_checkout_kwargs(reviews_dir, review_checkouts, legacy_review_checkouts)
    reaped: list[int] = []
    for pr_number in sorted(completed_prs):
        if pr_number in alive_pr_numbers:
            continue
        if remove_review_checkout(repo_root, pr_number, reviews_dir=reviews_dir, **kw):
            reaped.append(pr_number)
        _reap_review_sidecar(reviews_dir, pr_number)
    return reaped


def _reap_orphaned_review_checkouts(
    gh: GitHubLike,
    repo_root: Path,
    reviews_dir: Path,
    state_file: Path,
    config: OrchestratorConfig,
    write_gate: WriteGate,
    *,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
    checkout_scan_roots: tuple[Path, ...] | None = None,
) -> list[int]:
    write_gate = require_write_gate(write_gate)
    kw = review_checkout_kwargs(reviews_dir, review_checkouts, legacy_review_checkouts)
    state = load_state_locked(state_file)
    snapshot_prs = dict(state.get("prs") or {})
    snapshot_reviewer_quota = state.get("reviewer_quota")
    snapshot_events = list(state.get("events") or [])
    candidate_pr_numbers: set[int] = set()

    review_dispatch_keys = (
        "review_dispatch_status",
        "review_dispatch_pending_at",
        "review_dispatched_at",
        "review_dispatch_failed_at",
        "reviewer_pid",
        "reviewer_process_start_time",
    )
    for pr_key, entry in state.get("prs", {}).items():
        if not isinstance(entry, dict):
            continue
        if any(entry.get(field) is not None for field in review_dispatch_keys):
            try:
                candidate_pr_numbers.add(int(pr_key))
            except ValueError:
                continue

    candidate_pr_numbers.update(
        _paths.review_checkout_pr_numbers(
            checkout_scan_roots
            or _paths.review_checkout_scan_roots(
                review_checkouts or reviews_dir, legacy_review_checkouts
            )
        )
    )

    if not candidate_pr_numbers:
        return []

    alive_pr_numbers = _alive_review_worker_issue_numbers(reviews_dir)
    reaped: list[int] = []
    sweep_events: list[tuple[str, dict[str, Any]]] = []
    changed = False
    for pr_number in sorted(candidate_pr_numbers):
        try:
            pr = gh.pr_view(pr_number)
        except Exception:
            continue
        if not isinstance(pr, dict):
            continue

        gh_state = str(pr.get("state") or "").upper()
        if gh_state not in ("MERGED", "CLOSED"):
            continue

        if pr_number in alive_pr_numbers:
            continue

        pr_key = str(pr_number)
        pr_state = state["prs"].get(pr_key, {})
        new_pr_state = without_review_dispatch_claim(pr_state)
        new_pr_state["number"] = pr_number
        if gh_state == "MERGED":
            new_pr_state["status"] = "merged"
            if pr_state.get("status") != "merged":
                new_pr_state["merged_at"] = utc_now()
        else:
            new_pr_state["status"] = "closed"
        state["prs"][pr_key] = new_pr_state
        changed = True

        state, removed = _remove_review_checkout_with_warning(
            state,
            repo_root,
            reviews_dir,
            pr_number,
            write_gate=write_gate,
            state_file=state_file,
            **kw,
        )
        _reap_review_sidecar(reviews_dir, pr_number)
        if removed:
            sweep_events.append(
                (
                    "review_dispatch_lifecycle_reaped",
                    {"pr_number": pr_number, "github_state": gh_state.lower()},
                )
            )
            reaped.append(pr_number)

    if changed:
        state = _append_sweep_events(
            state,
            sweep_events,
            max_size=config.runtime.event_ring_size,
            state_file=state_file,
            write_gate=write_gate,
        )
        _merge_on_write_save(
            state_file,
            state,
            write_gate=write_gate,
            snapshot_prs=snapshot_prs,
            snapshot_reviewer_quota=snapshot_reviewer_quota,
            snapshot_events=snapshot_events,
            event_ring_cap=config.runtime.event_ring_size,
        )

    return reaped


def _classify_review_dispatch_stalled_level(payload: dict[str, Any]) -> str | None:
    reason = payload.get("reason")
    if isinstance(reason, str) and reason.startswith(
        ("provider_throttled", "provider_api", "harness_auth_failed")
    ):
        return "warning"
    return None


def _append_sweep_events(
    state: dict[str, Any],
    sweep_events: list[tuple[str, dict[str, Any]]],
    max_size: int | None = None,
    *,
    state_file: Path | None = None,
    write_gate: WriteGate,
) -> dict[str, Any]:
    write_gate = require_write_gate(write_gate)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for kind, payload in sweep_events:
        grouped.setdefault(kind, []).append(payload)

    for kind, payloads in grouped.items():
        if len(payloads) == 1:
            state = write_gate.append_event(
                state, kind, payloads[0], max_size=max_size
            )  # event-consumer: pointer -- literal chosen at each sweep_events.append(...) site
        else:
            numbers: list[int] = []
            numbers_key = "numbers"
            for payload in payloads:
                if payload.get("issue_number") is not None:
                    numbers.append(payload["issue_number"])
                    numbers_key = "issue_numbers"
                elif payload.get("pr_number") is not None:
                    numbers.append(payload["pr_number"])
                    if numbers_key == "numbers":
                        numbers_key = "pr_numbers"
                elif payload.get("number") is not None:
                    numbers.append(payload["number"])
            state = write_gate.append_event(
                state,
                # event-consumer: pointer -- same kind loop variable as the single-payload
                f"{kind}_sweep",
                {
                    "count": len(payloads),
                    numbers_key: numbers,
                },
                max_size=max_size,
            )
    return state
