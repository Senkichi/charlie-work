from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Mapping

from . import atomic_write
from . import host as _host
from .dead_dispatched_timer import LOCAL_PARK_DEFER_FIELDS

from .dispatch_cadence import (  # noqa: F401 (deliberate re-export)
    arm_dispatch_stale_alert,
    backfill_dispatch_baseline,
    clear_dispatch_stale_alert,
    dispatch_baseline_needs_backfill,
    is_dispatch_stale_alert_due,
    last_non_empty_dispatch,
    mark_dispatch_baseline_backfill_attempted,
    record_non_empty_dispatch,
)
from .host.clock import format_utc
from .iso_timestamp import parse_iso_timestamp  # noqa: F401 (deliberate re-export)

from .periodic_pass_schedule import (  # noqa: F401 (deliberate re-export)
    _deescalation_pass,
    _reconcile_pass,
    _worktree_reclamation,
    arm_deescalation_pass,
    arm_reconcile_pass,
    is_deescalation_due,
    is_reconcile_due,
    is_worktree_reclamation_due,
    schedule_worktree_reclamation,
)

from .state_snapshot import read_state_snapshot  # noqa: F401 (deliberate re-export)

if TYPE_CHECKING:
    from .write_gate import WriteGate

STATE_VERSION = 1

_LOCK_TIMEOUT_SECONDS = 30

_LOAD_RETRY_ATTEMPTS = 3
_LOAD_RETRY_DELAY_SECONDS = 0.1

_SAVE_RETRY_ATTEMPTS = atomic_write.REPLACE_ATTEMPTS

_STALE_CLAIM_TIMEOUT_MINUTES = 30

DEFAULT_EVENT_RING_SIZE = 2000
EVENT_RING_SIZE = DEFAULT_EVENT_RING_SIZE

_REVIEW_STALE_CLAIM_TIMEOUT_MINUTES = 5

_REVIEW_DEAD_CLAIM_BACKSTOP_TIMEOUT_MINUTES = _REVIEW_STALE_CLAIM_TIMEOUT_MINUTES * 3

VALID_ISSUE_STATUSES: frozenset[str] = frozenset(
    {
        "dispatched",
        "dispatch_pending",
        "manifest_written",
        "dispatch_failed",
        "reviewing",
        "open_passive",
        "rework_requested",
        "approved",
        "blocked",
        "escalated",
        "closed",
    }
)

EXTERNALLY_DERIVED_ISSUE_STATUSES: frozenset[str] = frozenset({"closed"})
ORCHESTRATOR_OWNED_ISSUE_STATUSES: frozenset[str] = (
    VALID_ISSUE_STATUSES - EXTERNALLY_DERIVED_ISSUE_STATUSES
)

SINK_STATUSES: frozenset[str] = frozenset({"escalated", "blocked"})

PASSIVE_OPEN_STATUS = "open_passive"

ESCALATION_REASON_CLASSES: frozenset[str] = frozenset({"mechanical", "judgment", "policy"})

ESCALATION_REASON_CLASS_BY_EVENT_KIND: Mapping[str, str] = MappingProxyType(
    {
        "session_failed_escalated": "mechanical",
        "review_dispatch_escalated": "mechanical",
        "infra_rerun_escalated": "mechanical",
        "dispatch_cross_repo_escalated": "mechanical",
        "local_merge_rework_escalated": "mechanical",
    }
)
DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS: frozenset[str] = frozenset(
    {
        "janitor_rework_escalated",
        "rescue_review_escalated",
        "record_review",
        "janitor_gate",
        "ci_run_never_created",
        "rework_label_skipped_issue_closed",
    }
)


def escalation_reason_class(reason_class: str) -> str:
    if reason_class not in ESCALATION_REASON_CLASSES:
        raise ValueError(f"invalid escalation reason_class: {reason_class!r}")
    return reason_class


def clear_escalation(entry: dict[str, Any]) -> dict[str, Any]:
    entry.pop("escalation_reason", None)
    entry.pop("reason_class", None)
    entry.pop("escalation_reasons_seen", None)
    return entry


def clear_escalation_on_issue_prs(state: dict[str, Any], issue_number: int) -> bool:
    cleared_any = False
    for key, entry in state.get("prs", {}).items():
        if isinstance(entry, dict) and entry.get("issue_number") == issue_number and key.isdigit():
            clear_escalation(entry)
            cleared_any = True
    return cleared_any


logger = logging.getLogger(__name__)


class StateLockBusy(RuntimeError): ...


_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def utc_now() -> str:
    return format_utc(_host.current().clock.now())


def age_days_since(timestamp: str | None, *, now: datetime | None = None) -> float | None:
    if not timestamp:
        return None
    try:
        since_dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    resolved_now = now if now is not None else _host.current().clock.now()
    return round((resolved_now - since_dt).total_seconds() / 86400.0, 2)


def without_review_dispatch_claim(pr_state: dict[str, Any]) -> dict[str, Any]:
    return {
        **pr_state,
        "review_dispatch_status": None,
        "review_dispatch_pending_at": None,
        "review_dispatched_at": None,
        "review_dispatch_failed_at": None,
        "reviewer_pid": None,
        "reviewer_process_start_time": None,
    }


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _canonical_started_at(started_at: Any, process_start_time: Any | None = None) -> str:
    if started_at is None:
        started_at_str = ""
    else:
        started_at_str = str(started_at).strip()
    if started_at_str in {"", "None", "null"}:
        started_at_str = ""

    if started_at_str:
        try:
            parsed = datetime.fromisoformat(started_at_str)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            parsed = parsed.astimezone(UTC)
            return parsed.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        except (ValueError, TypeError):
            pass

    fallback_ts = _to_float(process_start_time)
    if fallback_ts is None and started_at_str:
        fallback_ts = _to_float(started_at_str)
    if fallback_ts is not None:
        try:
            parsed = datetime.fromtimestamp(fallback_ts, tz=UTC)
            return parsed.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        except (ValueError, OSError, OverflowError):
            pass

    raise ValueError(
        f"started_at must be a valid ISO-8601 timestamp or numeric Unix timestamp; "
        f"got {started_at!r}"
    )


def is_claim_stale(
    claim_timestamp: str | None,
    *,
    timeout_minutes: int = _STALE_CLAIM_TIMEOUT_MINUTES,
    now: datetime | None = None,
) -> bool:
    if not claim_timestamp:
        return False
    try:
        claim_time = datetime.fromisoformat(claim_timestamp.replace("Z", "+00:00"))
        resolved_now = now if now is not None else _host.current().clock.now()
        age = resolved_now - claim_time
        return age > timedelta(minutes=timeout_minutes)
    except (ValueError, TypeError):
        return True


def _operator_claim_timestamp(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    return entry.get("operator_claimed_at") or None


def is_operator_claimed(entry: Any) -> bool:
    return _operator_claim_timestamp(entry) is not None


def operator_claimed_issues(data: dict[str, Any]) -> set[int]:
    claimed: set[int] = set()
    for issue_number_str, entry in data.get("issues", {}).items():
        if is_operator_claimed(entry):
            try:
                claimed.add(int(issue_number_str))
            except (ValueError, TypeError):
                continue
    return claimed


def stale_operator_claims(
    data: dict[str, Any], threshold_minutes: int = _STALE_CLAIM_TIMEOUT_MINUTES
) -> set[int]:
    now = _host.current().clock.now()
    stale: set[int] = set()
    for issue_number_str, entry in data.get("issues", {}).items():
        timestamp = _operator_claim_timestamp(entry)
        if not timestamp:
            continue
        try:
            claim_time = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if (now - claim_time) > timedelta(minutes=threshold_minutes):
                stale.add(int(issue_number_str))
        except (ValueError, TypeError):
            stale.add(int(issue_number_str))
    return stale


def set_operator_claimed(
    data: dict[str, Any], issue_number: int, timestamp: str | None = None
) -> dict[str, Any]:
    timestamp = timestamp or utc_now()
    issue_key = str(issue_number)
    entry = {
        **data.get("issues", {}).get(issue_key, {}),
        "number": issue_number,
        "operator_claimed_at": timestamp,
    }
    return {**data, "issues": {**data.get("issues", {}), issue_key: entry}}


def release_operator_claimed(data: dict[str, Any], issue_number: int) -> dict[str, Any]:
    issue_key = str(issue_number)
    entry = {
        k: v
        for k, v in data.get("issues", {}).get(issue_key, {}).items()
        if k != "operator_claimed_at"
    }
    if not entry:
        issues = {k: v for k, v in data.get("issues", {}).items() if k != issue_key}
    else:
        issues = {**data.get("issues", {}), issue_key: entry}
    return {**data, "issues": issues}


@contextmanager
def advisory_file_lock(path: Path):
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_file = None
    acquired = False

    def _lock_busy() -> StateLockBusy:
        logger.warning(f"Failed to acquire lock on {lock_path} after {_LOCK_TIMEOUT_SECONDS}s")
        return StateLockBusy(
            f"Could not acquire state lock at {lock_path} within {_LOCK_TIMEOUT_SECONDS}s"
        )

    start = time.monotonic()
    thread_lock = _thread_lock_for(path)
    if not thread_lock.acquire(
        timeout=max(0.0, _LOCK_TIMEOUT_SECONDS - (time.monotonic() - start))
    ):
        raise _lock_busy()
    try:
        lock_path.touch()

        if sys.platform == "win32":
            import msvcrt

            lock_file = lock_path.open("r+b", encoding=None)
            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() - start >= _LOCK_TIMEOUT_SECONDS:
                        raise _lock_busy()
                    time.sleep(0.1)
        else:
            import fcntl

            lock_file = lock_path.open("r+b", encoding=None)
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except (IOError, BlockingIOError):
                    if time.monotonic() - start >= _LOCK_TIMEOUT_SECONDS:
                        raise _lock_busy()
                    time.sleep(0.1)

        yield
    finally:
        if lock_file is not None:
            if acquired:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                lock_file.close()
            except OSError:
                pass
        thread_lock.release()


@contextmanager
def state_lock(state_path: Path):
    with advisory_file_lock(state_path):
        yield


def empty_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "generated_at": utc_now(),
        "issues": {},
        "prs": {},
        "events": [],
        "throttled_until": None,
    }


def _quarantine_state(path: Path, exc: Exception) -> None:
    quarantine = path.with_name(f"{path.name}.corrupt-{utc_now().replace(':', '')}")
    logger.error(
        "State file %s is unrecoverable (%s: %s); quarantining to %s",
        path,
        type(exc).__name__,
        exc,
        quarantine,
    )
    try:
        path.replace(quarantine)
    except OSError as move_err:
        logger.error("Failed to quarantine state file %s: %s", path, move_err)


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return empty_state()

    data: Any = None
    for attempt in range(_LOAD_RETRY_ATTEMPTS):
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
        except json.JSONDecodeError as exc:
            _quarantine_state(path, exc)
            return empty_state()
        except (LookupError, ValueError) as exc:
            _quarantine_state(path, exc)
            return empty_state()
        except OSError as exc:
            if attempt < _LOAD_RETRY_ATTEMPTS - 1:
                time.sleep(_LOAD_RETRY_DELAY_SECONDS)
                continue
            _quarantine_state(path, exc)
            return empty_state()
        else:
            break

    if not isinstance(data, dict):
        return empty_state()
    data.setdefault("version", STATE_VERSION)
    data.setdefault("generated_at", utc_now())
    data.setdefault("issues", {})
    data.setdefault("prs", {})
    data.setdefault("events", [])
    data.setdefault("throttled_until", None)
    return data


def save_state(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    to_save = {**data, "generated_at": utc_now()}
    try:
        atomic_write.write_json_atomic(path, to_save)
    except PermissionError as exc:
        raise PermissionError(
            f"atomic replace of {path} failed after {_SAVE_RETRY_ATTEMPTS} "
            f"attempts: {exc}. This is usually a transient Windows sharing "
            f"violation (another process holds the file open); the previous "
            f"state file is intact."
        ) from exc
    return to_save


def load_state_locked(path: Path) -> dict[str, Any]:
    with state_lock(path):
        return load_state(path)


def append_event(
    data: dict[str, Any],
    kind: str,
    payload: dict[str, Any],
    max_size: int | None = None,
    *,
    state_path: Path | None = None,
    repo: str | None = None,
    level: str | None = None,
) -> dict[str, Any]:
    if max_size is None:
        max_size = EVENT_RING_SIZE
    events = list(data.get("events", []))
    events.append({"at": utc_now(), "kind": kind, "payload": payload})
    if len(events) > max_size:
        events = events[-max_size:]
    if state_path is not None:
        from .instrumentation import log_event

        log_event(state_path, kind, payload, repo=repo, level=level)
    return {**data, "events": events}


def is_throttled(data: dict[str, Any]) -> bool:
    throttled_until = data.get("throttled_until")
    if not throttled_until:
        return False
    try:
        throttle_time = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
        return _host.current().clock.now() < throttle_time
    except (ValueError, TypeError):
        return False


def set_throttled_until(
    data: dict[str, Any],
    throttled_until: str,
    *,
    source: str,
    reason: str | None = None,
    adapter_kind: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    write_gate: WriteGate | None = None,
    state_path: Path | None = None,
    repo: str | None = None,
) -> dict[str, Any]:
    previous = data.get("throttled_until")
    if previous and is_throttled(data):
        try:
            existing_dt = datetime.fromisoformat(str(previous).replace("Z", "+00:00"))
            new_dt = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
            if existing_dt.tzinfo is None:
                existing_dt = existing_dt.replace(tzinfo=UTC)
            if new_dt.tzinfo is None:
                new_dt = new_dt.replace(tzinfo=UTC)
            if existing_dt >= new_dt:
                return dict(data)
        except (ValueError, TypeError):
            pass
    new_data = {
        **data,
        "throttled_until": throttled_until,
        "throttle_reason": reason,
        "throttle_adapter_kind": adapter_kind,
        "throttle_harness": harness,
        "throttle_model": model,
    }
    if previous == throttled_until:
        return new_data
    payload = {
        "previous": previous,
        "throttled_until": throttled_until,
        "reason": reason,
        "adapter_kind": adapter_kind,
        "harness": harness,
        "model": model,
        "source": source,
    }
    if write_gate is not None:
        return write_gate.append_event(new_data, "throttle_window_set", payload)
    return append_event(new_data, "throttle_window_set", payload, state_path=state_path, repo=repo)


def record_dead_worker_failure_kind(
    data: dict[str, Any],
    issue_number: int,
    failure_kind: str,
    *,
    classified_at: str | None = None,
) -> dict[str, Any]:
    issues = data.get("issues")
    if not isinstance(issues, dict):
        return data
    issue_key = str(issue_number)
    entry = issues.get(issue_key)
    if not isinstance(entry, dict):
        return data
    stamped = {**entry, "dead_worker_failure_kind": failure_kind}
    if classified_at is not None:
        stamped["dead_worker_failure_classified_at"] = classified_at
    return {
        **data,
        "issues": {**issues, issue_key: stamped},
    }


def clear_dead_worker_failure_kind(entry: dict[str, Any]) -> None:
    entry.pop("dead_worker_failure_kind", None)
    entry.pop("dead_worker_failure_classified_at", None)
    entry.pop("throttle_reap_rearm_count", None)
    for field_name in LOCAL_PARK_DEFER_FIELDS:
        entry.pop(field_name, None)
    entry.pop("live_handoff_routed_outcome_at", None)


def _reviewer_quota(data: dict[str, Any]) -> dict[str, Any]:
    quota = data.get("reviewer_quota")
    if not isinstance(quota, dict):
        return {}
    return dict(quota)


def is_reviewer_quota_exhausted(data: dict[str, Any]) -> bool:
    throttled_until = _reviewer_quota(data).get("throttled_until")
    if not throttled_until:
        return False
    try:
        throttle_time = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
        return _host.current().clock.now() < throttle_time
    except (ValueError, TypeError):
        return False


def is_reviewer_probe_ready(data: dict[str, Any]) -> bool:
    probe_after = _reviewer_quota(data).get("probe_after")
    if not probe_after:
        return True
    try:
        probe_time = datetime.fromisoformat(probe_after.replace("Z", "+00:00"))
        return _host.current().clock.now() >= probe_time
    except (ValueError, TypeError):
        return True


def set_reviewer_quota_exhausted(
    data: dict[str, Any], *, throttled_until: str, probe_after: str
) -> dict[str, Any]:
    quota = _reviewer_quota(data)
    quota["throttled_until"] = throttled_until
    quota["probe_after"] = probe_after
    return {**data, "reviewer_quota": quota}


def mark_reviewer_quota_alerted(data: dict[str, Any]) -> dict[str, Any]:
    quota = _reviewer_quota(data)
    quota["alerted_at"] = utc_now()
    return {**data, "reviewer_quota": quota}


def clear_reviewer_quota(data: dict[str, Any]) -> dict[str, Any]:
    quota = _reviewer_quota(data)
    if not quota:
        return data
    quota.pop("throttled_until", None)
    quota.pop("probe_after", None)
    quota.pop("alerted_at", None)
    quota.pop("reset_at", None)
    return {**data, "reviewer_quota": quota}


def reviewer_quota_last_probe_cleared_at(data: dict[str, Any]) -> str | None:
    return _reviewer_quota(data).get("last_probe_cleared_at")


def defer_reviewer_probe_after(data: dict[str, Any], probe_after: str) -> dict[str, Any]:
    if not is_reviewer_quota_exhausted(data):
        return data
    quota = _reviewer_quota(data)
    current = quota.get("probe_after")
    if current:
        try:
            current_dt = datetime.fromisoformat(current.replace("Z", "+00:00"))
            new_dt = datetime.fromisoformat(probe_after.replace("Z", "+00:00"))
            if current_dt >= new_dt:
                return data
        except (ValueError, TypeError):
            pass
    quota["probe_after"] = probe_after
    return {**data, "reviewer_quota": quota}


def _quota_probe(data: dict[str, Any]) -> dict[str, Any]:
    probe = data.get("quota_probe")
    if not isinstance(probe, dict):
        return {}
    return dict(probe)


def is_quota_probe_armed(data: dict[str, Any]) -> bool:
    return bool(_quota_probe(data).get("next_probe_at"))


def is_quota_probe_due(data: dict[str, Any]) -> bool:
    next_at = _quota_probe(data).get("next_probe_at")
    if not next_at:
        return False
    try:
        next_time = datetime.fromisoformat(next_at.replace("Z", "+00:00"))
        return _host.current().clock.now() >= next_time
    except (ValueError, TypeError):
        return True


def arm_quota_probe(data: dict[str, Any], next_probe_at: str) -> dict[str, Any]:
    probe = _quota_probe(data)
    probe["next_probe_at"] = next_probe_at
    return {**data, "quota_probe": probe}


def disarm_quota_probe(data: dict[str, Any]) -> dict[str, Any]:
    probe = _quota_probe(data)
    if not probe:
        return data
    probe.pop("next_probe_at", None)
    return {**data, "quota_probe": probe}


def is_operator_queue_review_due(data: dict[str, Any]) -> bool:
    next_at = _deescalation_pass(data).get("next_operator_queue_review_at")
    if not next_at:
        return True
    try:
        next_time = datetime.fromisoformat(next_at.replace("Z", "+00:00"))
        return _host.current().clock.now() >= next_time
    except (ValueError, TypeError):
        return True


def arm_operator_queue_review(
    data: dict[str, Any], next_operator_queue_review_at: str
) -> dict[str, Any]:
    section = _deescalation_pass(data)
    section["next_operator_queue_review_at"] = next_operator_queue_review_at
    return {**data, "deescalation_pass": section}


def operator_queue_impact_baseline(data: dict[str, Any]) -> dict[str, Any] | None:
    section = _deescalation_pass(data)
    baseline = section.get("operator_queue_impact_signature")
    return dict(baseline) if isinstance(baseline, dict) else None


def record_operator_queue_impact_signature(
    data: dict[str, Any],
    *,
    root_issue_numbers: list[int],
    over_threshold: bool,
    age_bucket: str,
    alerted_at: str,
) -> dict[str, Any]:
    section = _deescalation_pass(data)
    section["operator_queue_impact_signature"] = {
        "root_issue_numbers": sorted(root_issue_numbers),
        "over_threshold": over_threshold,
        "age_bucket": age_bucket,
        "alerted_at": alerted_at,
    }
    return {**data, "deescalation_pass": section}


def clear_operator_queue_impact_baseline(data: dict[str, Any]) -> dict[str, Any]:
    section = _deescalation_pass(data)
    if "operator_queue_impact_signature" not in section:
        return data
    section.pop("operator_queue_impact_signature", None)
    return {**data, "deescalation_pass": section}


def any_quota_exhausted_indicator(data: dict[str, Any]) -> bool:
    return is_throttled(data) or is_reviewer_quota_exhausted(data)


def _root_throttle_is_claude_code_shaped(data: dict[str, Any]) -> bool:
    return data.get("throttle_reason") != "provider_auth" and data.get(
        "throttle_adapter_kind"
    ) in (None, "claude-code")


def is_quota_probe_actionable(data: dict[str, Any]) -> bool:
    if is_reviewer_quota_exhausted(data):
        return True
    return is_throttled(data) and _root_throttle_is_claude_code_shaped(data)


def clear_quota_throttles(data: dict[str, Any]) -> dict[str, Any]:
    cleared = data
    cleared_root = _root_throttle_is_claude_code_shaped(data)
    if cleared_root:
        cleared = {
            **cleared,
            "throttled_until": None,
            "throttle_reason": None,
            "throttle_adapter_kind": None,
            "throttle_harness": None,
            "throttle_model": None,
        }
    cleared = clear_reviewer_quota(cleared)
    reviewer_quota = cleared.get("reviewer_quota") or {}
    if is_reviewer_quota_exhausted(data) or cleared_root:
        reviewer_quota = {
            **reviewer_quota,
            "consecutive_probe_failures": 0,
            "last_probe_cleared_at": _host.current()
            .clock.now()
            .isoformat()
            .replace("+00:00", "Z"),
        }
        cleared = {**cleared, "reviewer_quota": reviewer_quota}
    return cleared
