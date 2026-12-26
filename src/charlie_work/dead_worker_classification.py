from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import role_quota_ledger, worker_fate
from .dispatch_selection import _credit_worker_death
from .failure_classifier import log_is_stream_json, signature_match_text
from .rework_attempt_exemption import (
    exempt_provider_throttle_rework_death,
    is_provider_throttle_rework_death,
)
from .throttle_signatures import (
    is_provider_auth_failure,
    match_quota_tail,
    match_throttle_tail,
)
from .worker import iter_workers
from .write_gate import WriteGate, require_write_gate

if TYPE_CHECKING:
    from .adapter_fate_profile import AdapterFateProfile
    from .config import OrchestratorConfig
    from .worker import WorkerView


_TERMINAL_THROTTLE_LINES = 5


def _worker_view_for_entry(
    sessions_dir: Path,
    entry: dict[str, Any],
    issue_number: int,
) -> WorkerView | None:
    worker_pid = entry.get("worker_pid")
    matches = [
        view
        for view in iter_workers(sessions_dir)
        if view.issue_number == issue_number and (worker_pid is None or view.pid == worker_pid)
    ]
    return matches[0] if len(matches) == 1 else None


def _persist_on_locked_entry(
    entry: dict[str, Any],
    state: dict[str, Any],
    issue_number: int,
    failure: worker_fate.FailureEvidence,
    *,
    adapter_kind: str,
    now: datetime,
    source: str,
    write_gate: WriteGate,
) -> None:
    write_gate = require_write_gate(write_gate)
    key = str(issue_number)
    issues_before = state.get("issues")
    before = issues_before.get(key) if isinstance(issues_before, dict) else None
    new_state = worker_fate.persist_failure(
        state,
        issue_number,
        failure,
        adapter_kind=adapter_kind,
        now=now,
        source=source,
        write_gate=write_gate,
    )
    state.update(new_state)
    stamped = new_state.get("issues", {}).get(key) if isinstance(new_state, dict) else None
    if not isinstance(stamped, dict):
        return
    missing = object()
    prior = before if isinstance(before, dict) else {}
    entry.update({k: v for k, v in stamped.items() if prior.get(k, missing) != v})
    if before is entry:
        state["issues"][key] = entry


def resolve_dead_worker_failure_kind(
    entry: dict[str, Any],
    sessions_dir: Path,
    issue_number: int,
    state: dict[str, Any],
    config: OrchestratorConfig,
    *,
    write_gate: WriteGate,
    now: datetime | None = None,
    classify_log: bool = True,
) -> str | None:
    write_gate = require_write_gate(write_gate)
    stamped = worker_fate.persisted_failure(entry).kind
    if stamped is not None:
        return stamped
    if not classify_log:
        return None
    classified = classify_dead_worker_log(entry, sessions_dir, issue_number, config, now=now)
    if classified is None:
        return None
    adapter_kind, failure = classified
    _persist_on_locked_entry(
        entry,
        state,
        issue_number,
        failure,
        adapter_kind=adapter_kind,
        now=now if now is not None else datetime.now(UTC),
        source="dead_worker_classification",
        write_gate=write_gate,
    )
    return failure.kind


def classify_dead_worker_log(
    entry: dict[str, Any],
    sessions_dir: Path,
    issue_number: int,
    config: OrchestratorConfig,
    *,
    now: datetime | None = None,
) -> tuple[str, worker_fate.FailureEvidence] | None:
    view = _worker_view_for_entry(sessions_dir, entry, issue_number)
    if view is None:
        return None

    profile = worker_fate.profile_for(view.adapter_kind)
    if profile is None or profile.record_failure is None:
        return None
    failure_kind, throttled_until = profile.record_failure(
        sessions_dir,
        issue_number,
        config=config,
        now=now,
    )
    if failure_kind is None:
        return None
    return view.adapter_kind, worker_fate.FailureEvidence.from_classification(
        failure_kind,
        throttled_until,
        fresh=True,
        role_key=role_quota_ledger.role_key_for_view(sessions_dir, view),
    )


def _terminal_is_throttle_error(
    terminal: str,
    profile: AdapterFateProfile | None,
    config: OrchestratorConfig,
    *,
    cut: bool = False,
    stream_json: bool | None = None,
) -> bool:
    match_text = signature_match_text(terminal, cut=cut, stream_json=stream_json)
    if (
        profile is not None
        and profile.account_error_detection
        and is_provider_auth_failure(match_text)
    ):
        return True
    if match_quota_tail(match_text, config.runtime.quota_error_markers):
        return True
    matched, _ = match_throttle_tail(match_text, config.runtime.throttle_error_markers)
    return matched


def classify_clean_exit_throttle(
    entry: dict[str, Any],
    sessions_dir: Path,
    issue_number: int,
    config: OrchestratorConfig,
    *,
    now: datetime | None = None,
) -> tuple[str, worker_fate.FailureEvidence] | None:
    view = _worker_view_for_entry(sessions_dir, entry, issue_number)
    if view is None or not view.log_path:
        return None
    profile = worker_fate.profile_for(view.adapter_kind)
    if profile is None or profile.record_failure is None:
        return None
    log_path = Path(view.log_path)
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    tail = log_text[-2048:] if len(log_text) > 2048 else log_text
    cut = len(log_text) > len(tail)
    stream_json = log_is_stream_json(log_text)
    non_blank = [line for line in tail.splitlines() if line.strip()]
    if not non_blank:
        return None
    cut_reaches_window = cut and len(non_blank) <= _TERMINAL_THROTTLE_LINES
    terminal_lines = non_blank[-_TERMINAL_THROTTLE_LINES:]
    if not _terminal_is_throttle_error(
        "\n".join(terminal_lines),
        profile,
        config,
        cut=cut_reaches_window,
        stream_json=stream_json,
    ):
        return None
    failure_kind, throttled_until = profile.record_failure(
        sessions_dir,
        issue_number,
        config=config,
        now=now,
    )
    if not is_provider_throttle_rework_death(failure_kind):
        return None
    return view.adapter_kind, worker_fate.FailureEvidence.from_classification(
        failure_kind,
        throttled_until,
        fresh=True,
        role_key=role_quota_ledger.role_key_for_view(sessions_dir, view),
    )


def exempt_clean_exit_throttle_death(
    entry: dict[str, Any],
    sessions_dir: Path,
    issue_number: int,
    state: dict[str, Any],
    config: OrchestratorConfig,
    *,
    write_gate: WriteGate,
    dispatched_at: str | None = None,
    pr_number: int | None = None,
    now: datetime | None = None,
) -> str | None:
    write_gate = require_write_gate(write_gate)
    stamped = worker_fate.persisted_failure(entry).kind
    if stamped is not None:
        failure_kind = stamped
    else:
        classified = classify_clean_exit_throttle(
            entry, sessions_dir, issue_number, config, now=now
        )
        if classified is None:
            return None
        adapter_kind, failure = classified
        _persist_on_locked_entry(
            entry,
            state,
            issue_number,
            failure,
            adapter_kind=adapter_kind,
            now=now if now is not None else datetime.now(UTC),
            source="dead_worker_classification",
            write_gate=write_gate,
        )
        failure_kind = failure.kind
    if not exempt_provider_throttle_rework_death(
        state,
        issue_number,
        entry,
        failure_kind,
        dispatched_at=dispatched_at,
        pr_number=pr_number,
        source="orphan_sweep_clean_exit",
        write_gate=write_gate,
    ):
        return None
    return failure_kind


def classify_and_credit_dead_worker(
    entry: dict[str, Any],
    sessions_dir: Path,
    issue_number: int,
    state: dict[str, Any],
    config: OrchestratorConfig,
    *,
    write_gate: WriteGate,
    at: str,
    now: datetime | None = None,
    classify_log: bool = True,
    dispatched_at: str | None = None,
    pr_number: int | None = None,
) -> str | None:
    write_gate = require_write_gate(write_gate)
    failure_kind = resolve_dead_worker_failure_kind(
        entry,
        sessions_dir,
        issue_number,
        state,
        config,
        write_gate=write_gate,
        now=now,
        classify_log=classify_log,
    )
    if not worker_fate.persisted_failure(entry).is_throttle:
        entry["worker_death_at"] = _credit_worker_death(entry, at=at, kind=failure_kind)
    exempt_provider_throttle_rework_death(
        state,
        issue_number,
        entry,
        failure_kind,
        dispatched_at=dispatched_at,
        pr_number=pr_number,
        source="orphan_sweep_credit",
        write_gate=write_gate,
    )
    return failure_kind
