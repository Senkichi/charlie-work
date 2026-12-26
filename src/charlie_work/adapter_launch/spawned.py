"""Spawned launch phase shared by the adapter launch functions.

The phase owns the post-spawn tail once ``Popen`` has returned: read the
process start time, start the Terminal-record watcher best-effort, write
the Writer marker best-effort, announce the launch, build the record, and
write its Sidecar. A Sidecar write ``OSError`` stops the spawned Worker
through ``launch_post_spawn`` and comes back as ``SidecarWriteFailed``;
the caller owns checkout teardown and the one ``launch_failed`` event.
The phase never waits on the process, emits no event, and tears nothing
down itself.
"""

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
    """Build the post-spawn operations for one Adapter view kind.

    The Sidecar access is resolved before a process exists so a harness with
    no Sidecar cannot leave a spawned Worker unrecorded. The Terminal-record
    gate is evaluated when the watcher op runs: an unknown profile or a lookup
    failure fails open and starts the watcher.
    """
    from .. import adapter_fate_profile

    profile = adapter_fate_profile.profile_for(view_kind)
    if profile is None or profile.sidecar is None:
        raise ValueError(f"no Sidecar access for view kind {view_kind!r}")
    access = profile.sidecar

    def start_watcher(process: subprocess.Popen[Any], outcome_worktree: Path | None) -> object:
        try:
            from .. import worker_fate  # lazy: the profile table reaches back into the Adapters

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
    """The post-spawn Sidecar write raised OSError; the Worker has been stopped."""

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
    """Run the post-spawn launch tail without blocking on the Worker."""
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
