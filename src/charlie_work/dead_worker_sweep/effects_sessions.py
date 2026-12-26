from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import (
    OrchestratorConfig,
)
from ..orphan_sweep import sweep_orphan_processes
from .. import host as _host
from ..state import (
    load_state,
    state_lock,
)
from ..worker import WorkerHealth, WorkerView
from ..write_gate import WriteGate, require_write_gate


STARTUP_DEATH_THRESHOLD_SECONDS: int = 60


def _is_startup_death(failure_kind: str | None, runtime_seconds: float) -> bool:
    if failure_kind is None:
        return False
    if failure_kind == "launch_failed":
        return True
    if failure_kind == "stalled" and runtime_seconds < STARTUP_DEATH_THRESHOLD_SECONDS:
        return True
    return False


def _worker_death_bounded_runtime_seconds(worker: WorkerView) -> float:
    from datetime import UTC, datetime

    try:
        started_at = datetime.fromisoformat(worker.started_at)
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return 0.0

    death_ts: float | None = None
    log_stat = worker.log_stat()
    if log_stat is not None:
        death_ts = log_stat.st_mtime
    if death_ts is None and worker.last_activity_at is not None:
        from ..worker import _iso_to_timestamp

        death_ts = _iso_to_timestamp(worker.last_activity_at)
    if death_ts is None:
        return 0.0
    return max(0.0, death_ts - started_at.timestamp())


def _session_failed_relabeled_payload(
    *,
    issue_number: int,
    reason: str,
    failure_kind: str | None = None,
    removed_labels: list[str] | tuple[str, ...] = (),
    added_ready: bool = False,
    label_write_ok: bool = True,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "issue_number": issue_number,
        "reason": reason,
        "removed_labels": sorted(removed_labels),
        "added_ready": added_ready,
        "label_write_ok": label_write_ok,
    }
    if failure_kind is not None:
        payload["failure_kind"] = failure_kind
    if extra:
        payload.update(extra)
    return payload


def _emit_session_failed_relabeled(
    state: dict[str, Any],
    *,
    issue_number: int,
    reason: str,
    failure_kind: str | None = None,
    removed_labels: list[str] | tuple[str, ...] = (),
    added_ready: bool = False,
    label_write_ok: bool = True,
    state_path: Path | None = None,
    write_gate: WriteGate,
    **extra: Any,
) -> dict[str, Any]:
    write_gate = require_write_gate(write_gate)
    return write_gate.append_event(
        state,
        "session_failed_relabeled",
        _session_failed_relabeled_payload(
            issue_number=issue_number,
            reason=reason,
            failure_kind=failure_kind,
            removed_labels=removed_labels,
            added_ready=added_ready,
            label_write_ok=label_write_ok,
            **extra,
        ),
    )


def _detect_stalled_sessions(
    sessions_dir: Path, config: OrchestratorConfig, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    from ..post_mortem import read_post_mortem
    from ..worker import classify_worker_health, iter_workers, real_activity_probe_for

    if not config.watchdog.enabled:
        return []

    stalled_entries: list[dict[str, Any]] = []
    if now is None:
        now = _host.current().clock.now()

    for w in iter_workers(sessions_dir):
        if w.pid is None or w.error is not None:
            continue

        probe = real_activity_probe_for(w, config, now)
        health = classify_worker_health(w, config, now, probe)

        if health in (WorkerHealth.STALLED, WorkerHealth.DEAD):
            entry: dict[str, Any] = {
                "issue": w.issue_number,
                "pid": w.pid,
                "health": health.name,
            }
            if health is WorkerHealth.DEAD:
                post_mortem = read_post_mortem(sessions_dir, w.issue_number)
                if post_mortem is not None:
                    entry["terminal_tool"] = post_mortem.terminal_tool
                    entry["terminal_reason"] = post_mortem.terminal_reason
            stalled_entries.append(entry)

    return stalled_entries


def _orphan_head_fingerprint(remote_sha: str | None, local_sha: str | None) -> str:
    return f"{remote_sha or 'none'}:{local_sha or 'none'}"


_ZERO_ARTIFACT_ESCALATION_THRESHOLD = 2


def _is_zero_artifact_dispatch_loop(sessions_dir: Path, issue_number: int) -> bool:
    from ..post_mortem import read_post_mortem

    record = read_post_mortem(sessions_dir, issue_number)
    if record is None:
        return False
    if len(record.attempts) < _ZERO_ARTIFACT_ESCALATION_THRESHOLD:
        return False
    return all(attempt.ahead_of_main == 0 for attempt in record.attempts)


def _sweep_orphan_processes_for_dead_sessions(
    sessions_dir: Path,
    state_file: Path,
    config: OrchestratorConfig,
    *,
    write_gate: WriteGate,
) -> None:
    write_gate = require_write_gate(write_gate)
    from .. import worker_fate
    from ..devin_shell import read_session_records
    from ..claude_code import read_worker_records

    dead_worktree_paths: set[str] = set()

    for record in read_session_records(sessions_dir):
        if record.pid is None or record.error is not None:
            continue
        if not worker_fate.is_alive(record.pid, record.process_start_time):
            dead_worktree_paths.add(record.worktree_path)

    for record in read_worker_records(sessions_dir, adapter_kind=None):
        if record.pid is None or record.error is not None:
            continue
        if not worker_fate.is_alive(record.pid, record.process_start_time):
            dead_worktree_paths.add(record.worktree_path)

    for worktree_path in dead_worktree_paths:
        orphan_processes = sweep_orphan_processes(worktree_path)
        if orphan_processes:
            killed_orphans: list[int] = []
            for orphan in orphan_processes:
                write_gate.kill_process(orphan["pid"])
                killed_orphans.append(orphan["pid"])

            with state_lock(state_file):
                state = load_state(state_file)
                state = write_gate.append_event(
                    state,
                    "orphan_processes_killed",
                    {
                        "worktree_path": worktree_path,
                        "orphan_pids": [o["pid"] for o in orphan_processes],
                        "killed_orphans": killed_orphans,
                        "orphan_processes": [
                            {
                                "pid": o["pid"],
                                "name": o.get("name"),
                                "command_line": o.get("command_line"),
                            }
                            for o in orphan_processes
                        ],
                    },
                )
                write_gate.save_state(state)


def _log_worker_census(sessions_dir: Path) -> None:
    import logging

    logger = logging.getLogger(__name__)

    from .. import worker_fate
    from ..claude_code import read_worker_records
    from ..devin_shell import read_session_records

    now = _host.current().clock.now()

    def _age_seconds(started_at: str) -> int | None:
        try:
            started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError):
            return None
        return int((now - started).total_seconds())

    entries: list[str] = []
    for record in read_worker_records(sessions_dir, adapter_kind=None):
        if (
            record.pid is None
            or record.error is not None
            or not worker_fate.is_alive(record.pid, record.process_start_time)
        ):
            continue
        entries.append(
            f"(adapter={record.adapter_kind} issue={record.issue_number} "
            f"worktree={record.worktree_path} pid={record.pid} "
            f"cap={record.xdist_cap} age_s={_age_seconds(record.started_at)})"
        )
    for record in read_session_records(sessions_dir):
        if (
            record.pid is None
            or record.error is not None
            or not worker_fate.is_alive(record.pid, record.process_start_time)
        ):
            continue
        entries.append(
            f"(adapter=devin-shell issue={record.issue_number} "
            f"worktree={record.worktree_path} pid={record.pid} "
            f"cap={record.xdist_cap} age_s={_age_seconds(record.started_at)})"
        )

    logger.info("worker census: n_alive=%d %s", len(entries), " ".join(entries) or "[]")


def _issues_with_live_workers(sessions_dir: Path) -> set[int]:
    return _host.current().sessions.live_issue_numbers(sessions_dir)
