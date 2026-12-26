from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .adapters import SessionDispatchResult, SessionRequest
from .config import PRIOR_WORKER_STILL_ALIVE_FAILURE_KIND
from . import host as _host
from .orphan_sweep import sweep_orphan_processes
from .worktree import worktree_path_for_branch
from .write_gate import WriteGate, require_write_gate


def _reap_superseded_workers(
    issue_number: int,
    issue_entry: dict[str, Any],
    sessions_dir: Path,
    *,
    worktree_path: Path | None = None,
    write_gate: WriteGate,
) -> list[int]:
    write_gate = require_write_gate(write_gate)
    from .worker import iter_workers

    candidates: dict[int, dict[str, Any]] = {}
    for w in iter_workers(sessions_dir):
        if w.issue_number != issue_number or w.error is not None:
            continue
        if not isinstance(w.pid, int) or w.pid <= 0:
            continue
        candidates[w.pid] = {
            "process_start_time": w.process_start_time,
            "session_id": w.session_id,
            "adapter_kind": w.adapter_kind,
            "worktree_path": w.worktree_path,
            "source": "sidecar",
        }

    for pid_key, start_key in (
        ("worker_pid", "worker_process_start_time"),
        ("last_known_worker_pid", "last_known_worker_process_start_time"),
    ):
        raw_pid = issue_entry.get(pid_key)
        try:
            pid = int(raw_pid) if raw_pid is not None else None
        except (TypeError, ValueError):
            pid = None
        if pid is None or pid <= 0:
            continue
        if pid in candidates:
            if candidates[pid]["process_start_time"] is None:
                candidates[pid]["process_start_time"] = issue_entry.get(start_key)
            continue
        candidates[pid] = {
            "process_start_time": issue_entry.get(start_key),
            "session_id": None,
            "adapter_kind": None,
            "worktree_path": str(worktree_path) if worktree_path is not None else "",
            "source": "state",
        }

    survivors: list[int] = []
    for pid, candidate in candidates.items():
        raw_start = candidate["process_start_time"]
        start_time = raw_start if isinstance(raw_start, (int, float)) else None
        if not _host.current().probe.is_alive(pid, start_time):
            continue
        if start_time is None:
            write_gate.log_event(
                kind="superseded_worker_reap_failed",
                payload={
                    "issue_number": issue_number,
                    "pid": pid,
                    "session_id": candidate["session_id"],
                    "adapter_kind": candidate["adapter_kind"],
                    "source": candidate["source"],
                    "worktree_path": candidate["worktree_path"],
                    "reason": "live prior worker has no process_start_time fingerprint",
                },
            )
            survivors.append(pid)
            continue
        killed_pids = write_gate.kill_process_tree(pid, start_time)
        if pid not in killed_pids and _host.current().probe.is_alive(pid, start_time):
            write_gate.log_event(
                kind="superseded_worker_reap_failed",
                payload={
                    "issue_number": issue_number,
                    "pid": pid,
                    "process_start_time": start_time,
                    "session_id": candidate["session_id"],
                    "adapter_kind": candidate["adapter_kind"],
                    "source": candidate["source"],
                    "worktree_path": candidate["worktree_path"],
                    "killed_pids": killed_pids,
                    "reason": "kill_process_tree did not terminate the process",
                },
            )
            survivors.append(pid)
            continue
        orphan_pids: list[int] = []
        sweep_path = candidate["worktree_path"] or (
            str(worktree_path) if worktree_path is not None else ""
        )
        if sweep_path:
            orphan_processes = sweep_orphan_processes(sweep_path)
            for orphan in orphan_processes:
                write_gate.kill_process(orphan["pid"])
                killed_pids.append(orphan["pid"])
            orphan_pids = [o["pid"] for o in orphan_processes]
        write_gate.log_event(
            kind="superseded_worker_reaped",
            payload={
                "issue_number": issue_number,
                "pid": pid,
                "process_start_time": start_time,
                "session_id": candidate["session_id"],
                "adapter_kind": candidate["adapter_kind"],
                "source": candidate["source"],
                "worktree_path": candidate["worktree_path"],
                "killed_pids": killed_pids,
                "orphan_pids": orphan_pids if orphan_pids else None,
            },
        )
    return survivors


def _reap_superseded_workers_for_launch(
    requests: Sequence[SessionRequest],
    issues: Mapping[str, Any],
    sessions_dir: Path,
    *,
    repo_root: Path,
    worktrees_dir: Path,
    adapter_label: Callable[[SessionRequest], str],
    write_gate: WriteGate,
) -> tuple[list[SessionRequest], list[SessionDispatchResult]]:
    launchable: list[SessionRequest] = []
    blocked: list[SessionDispatchResult] = []
    for request in requests:
        issue_entry = issues.get(str(request.issue_number), {})
        surviving = _reap_superseded_workers(
            request.issue_number,
            issue_entry if isinstance(issue_entry, dict) else {},
            sessions_dir,
            worktree_path=worktree_path_for_branch(repo_root, request.branch_name, worktrees_dir),
            write_gate=write_gate,
        )
        if surviving:
            blocked.append(
                SessionDispatchResult(
                    issue_number=request.issue_number,
                    issue_title=request.issue_title,
                    prompt_path=str(request.prompt_path),
                    branch_name=request.branch_name,
                    adapter=adapter_label(request),
                    ok=False,
                    error=(
                        "prior worker still alive after reap "
                        f"(pid(s): {surviving}); refusing to launch a "
                        "second worker into the same worktree"
                    ),
                    failure_kind=PRIOR_WORKER_STILL_ALIVE_FAILURE_KIND,
                    pid=surviving[0],
                )
            )
            continue
        launchable.append(request)
    return launchable, blocked
