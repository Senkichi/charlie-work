from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ci_fleet.host_io.manifest import (
    Absent,
    HostIo,
    VolumeProbe,
    load_manifest,
    probe_volume,
    resolve_manifest_path,
    volume_ok,
)

from . import layout
from .atomic_write import write_json_atomic

logger = logging.getLogger(__name__)

CUTOVER_FILENAME = "host-io-worker-cutover.json"
CUTOVER_SCHEMA = 1


@dataclass(frozen=True)
class WorkerIo:
    worker_root: Path
    uv_cache: Path
    drive: str


@dataclass(frozen=True)
class WorkerIoStatus:
    io: WorkerIo | None
    note: str


NO_WORKER_IO = WorkerIoStatus(None, "")


def resolve_worker_io(
    *,
    enabled: bool,
    manifest: str = "",
    probe: VolumeProbe | None = None,
) -> WorkerIoStatus:
    if not enabled:
        return WorkerIoStatus(None, "disabled by claude_code.host_io_worktrees")
    parsed = load_manifest(resolve_manifest_path(manifest))
    if isinstance(parsed, Absent):
        return WorkerIoStatus(None, "")
    if not isinstance(parsed, HostIo):
        note = f"host-io manifest {parsed.path} is invalid: {parsed.reason}"
        logger.warning("%s; worker worktrees stay on the default root", note)
        return WorkerIoStatus(None, note)
    ok, reason = volume_ok(parsed, probe=probe or probe_volume)
    if not ok:
        note = f"host-io volume unavailable: {reason}"
        logger.warning("%s; worker worktrees stay on the default root", note)
        return WorkerIoStatus(None, note)
    return WorkerIoStatus(
        WorkerIo(Path(parsed.worker_root), Path(parsed.worker_uv_cache), parsed.drive), ""
    )


def worktrees_root(io: WorkerIo, repo_root: Path) -> Path:
    return layout.worktrees_dir(io.worker_root / repo_root.name)


def reviews_root(io: WorkerIo, repo_root: Path) -> Path:
    return io.worker_root / repo_root.name / layout.REVIEWS_DIRNAME


def worker_env(io: WorkerIo | None) -> dict[str, str]:
    return {} if io is None else {"UV_CACHE_DIR": str(io.uv_cache)}


def record_cutover(
    fleet_dir: Path, io: WorkerIo | None, *, dry_run: bool, now: datetime | None = None
) -> bool:
    if io is None or dry_run:
        return False
    marker = fleet_dir / CUTOVER_FILENAME
    at = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if marker.exists():
            return False
        marker.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(marker, {"schema": CUTOVER_SCHEMA, "cutover_at": at})
    except OSError as exc:
        logger.warning("could not write host-io cutover marker %s: %s", marker, exc)
        return False
    return True
