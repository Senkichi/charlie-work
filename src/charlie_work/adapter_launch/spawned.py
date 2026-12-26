from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, Protocol, TypeVar

from .. import launch_post_spawn, process_utils
from ..process_utils import start_terminal_status_watcher, worker_terminal_status_path
from ..worktree import write_worktree_marker


class _HasToDict(Protocol):
    def to_dict(self) -> dict[str, Any]: ...


R = TypeVar("R", bound=_HasToDict)


@dataclass(frozen=True)
class SpawnedWorker:
    pid: int
    process_start_time: float | None


@dataclass(frozen=True)
class SpawnOps:
    process_start_time: Callable[[int], float | None]
    start_watcher: Callable[[subprocess.Popen[Any], Path | None], object]
    write_marker: Callable[..., object]
    write_sidecar: Callable[[dict[str, Any]], None]


def spawn_ops_for(view_kind: str, sessions_dir: Path, number: int) -> SpawnOps:
    from .. import adapter_fate_profile

    profile = adapter_fate_profile.profile_for(view_kind)
    if profile is None or profile.sidecar is None:
        raise ValueError(f"no Sidecar access for view kind {view_kind!r}")
    access = profile.sidecar

    def start_watcher(process: subprocess.Popen[Any], outcome_worktree: Path | None) -> object:
        try:
            from .. import worker_fate

            watcher_profile = worker_fate.profile_for(view_kind)
            writes_terminal_record = (
                watcher_profile is None or watcher_profile.writes_terminal_record
            )
        except Exception:
            writes_terminal_record = True
        if not writes_terminal_record:
            return None
        return start_terminal_status_watcher(
            process,
            worker_terminal_status_path(sessions_dir, number, access.terminal_suffix),
            worktree_path=outcome_worktree,
        )

    def write_sidecar(payload: dict[str, Any]) -> None:
        access.write(access.path(sessions_dir, number), payload)

    return SpawnOps(
        lambda pid: process_utils.get_process_start_time(pid),
        start_watcher,
        write_worktree_marker,
        write_sidecar,
    )


@dataclass(frozen=True)
class SidecarWriteFailed(Generic[R]):
    record: R
    spawned: SpawnedWorker
    error: str


def complete_launch(
    process: subprocess.Popen[Any],
    *,
    checkout_path: Path,
    session_id: str,
    outcome_worktree: Path | None,
    record_for: Callable[[SpawnedWorker], R],
    ops: SpawnOps,
    announce: Callable[[SpawnedWorker], None] | None = None,
) -> R | SidecarWriteFailed[R]:
    pid = process.pid
    spawned = SpawnedWorker(pid, ops.process_start_time(pid))
    launch_post_spawn.start_watcher_best_effort(ops.start_watcher, process, outcome_worktree)
    try:
        ops.write_marker(
            checkout_path,
            pid,
            session_id,
            process_start_time=spawned.process_start_time,
        )
    except OSError:
        pass
    if announce is not None:
        announce(spawned)
    record = record_for(spawned)
    try:
        ops.write_sidecar(record.to_dict())
    except OSError as exc:
        launch_post_spawn.abort_spawned_worker(
            pid,
            spawned.process_start_time,
            checkout_path,
            session_id,
        )
        return SidecarWriteFailed(
            record,
            spawned,
            f"post-spawn Sidecar write failed: {exc}",
        )
    return record
