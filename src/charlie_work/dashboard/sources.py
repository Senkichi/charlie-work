from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import layout

from ..instrumentation import _db_path
from ..supervisor_lifecycle import HEARTBEAT_FILENAME, supervisor_heartbeat_path

RUNNER_ALLOCATION_FILENAME = "runner-allocation.json"


@dataclass(frozen=True)
class RepoSource:
    key: str
    repo_root: Path
    state_dir: Path
    snapshot_path: Path
    events_db: Path


@dataclass(frozen=True)
class FleetSources:
    fleet_dir: Path
    registry: Path
    events_db: Path
    supervisor_heartbeat: Path
    runner_allocation: Path
    capacity_starvation_state: Path
    fleet_pause: Path


@dataclass(frozen=True)
class SnapshotRead:
    written_at: datetime | None
    age_seconds: float | None
    data: dict[str, Any] | None
    error: str | None


@dataclass(frozen=True)
class JsonRead:
    data: dict[str, Any] | None
    error: str | None


def fleet_sources(fleet_dir_override: str | None = None) -> FleetSources:
    root = layout.fleet_dir(override=fleet_dir_override)
    heartbeat = root / HEARTBEAT_FILENAME
    return FleetSources(
        fleet_dir=root,
        registry=layout.fleet_registry_path(override=fleet_dir_override),
        events_db=_db_path(heartbeat),
        supervisor_heartbeat=heartbeat,
        runner_allocation=root / RUNNER_ALLOCATION_FILENAME,
        capacity_starvation_state=layout.capacity_starvation_state_path(
            override=fleet_dir_override
        ),
        fleet_pause=layout.fleet_pause_path(override=fleet_dir_override),
    )


def read_registry(path: Path) -> tuple[dict[str, Any], str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"repos": {}}, None
    except OSError as exc:
        return {"repos": {}}, f"fleet registry unreadable: {path}: {exc}"
    try:
        data = json.loads(text)
    except ValueError as exc:
        return {"repos": {}}, f"fleet registry corrupt: {path}: {exc}"
    if not isinstance(data, dict) or not isinstance(data.get("repos", {}), dict):
        return {"repos": {}}, f"fleet registry corrupt: {path}: unexpected structure"
    return data, None


def load_repos(
    fleet_dir_override: str | None = None,
) -> tuple[tuple[RepoSource, ...], str | None]:
    data, error = read_registry(layout.fleet_registry_path(override=fleet_dir_override))
    out: list[RepoSource] = []
    for key, entry in sorted(data.get("repos", {}).items()):
        if not isinstance(entry, dict) or not entry.get("repo_root") or not entry.get("state_dir"):
            continue
        state_dir = Path(str(entry["state_dir"]))
        out.append(
            RepoSource(
                key=key,
                repo_root=Path(str(entry["repo_root"])),
                state_dir=state_dir,
                snapshot_path=layout.status_snapshot_path(state_dir),
                events_db=_db_path(layout.state_file_path(state_dir)),
            )
        )
    return tuple(out), error


def enumerate_repos(fleet_dir_override: str | None = None) -> tuple[RepoSource, ...]:
    return load_repos(fleet_dir_override)[0]


def orchestrator_events_db(fleet_dir_override: str | None = None) -> Path | None:
    heartbeat = read_json_file(supervisor_heartbeat_path(fleet_dir_override))
    root = (heartbeat.data or {}).get("orchestrator_root")
    if not isinstance(root, str) or not root:
        return None
    from ..supervise import _self_deploy_state_path

    return _db_path(_self_deploy_state_path(Path(root)))


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def read_json_file(path: Path) -> JsonRead:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return JsonRead(None, f"missing: {path}")
    except (OSError, ValueError) as exc:
        return JsonRead(None, f"unreadable: {path}: {exc}")
    if not isinstance(loaded, dict):
        return JsonRead(None, f"not a JSON object: {path}")
    return JsonRead(loaded, None)


def read_snapshot(repo: RepoSource, now: datetime) -> SnapshotRead:
    raw = read_json_file(repo.snapshot_path)
    if raw.data is None:
        return SnapshotRead(None, None, None, raw.error)
    written_at = _parse_utc(raw.data.get("snapshot_written_at"))
    if written_at is None:
        return SnapshotRead(
            None, None, None, f"no valid snapshot_written_at: {repo.snapshot_path}"
        )
    data = raw.data.get("data")
    if not isinstance(data, dict):
        return SnapshotRead(
            written_at, None, None, f"snapshot has no data object: {repo.snapshot_path}"
        )
    return SnapshotRead(written_at, (now - written_at).total_seconds(), data, None)


def open_events_ro(path: Path) -> tuple[sqlite3.Connection | None, str | None]:
    if not path.is_file():
        return None, f"missing: {path}"
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.Error as exc:
        return None, f"cannot open {path}: {exc}"
    return conn, None


def latest_event(conn: sqlite3.Connection, kind: str) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT id, ts, kind, payload, repo, correlation_id, pr_number, issue_number, level"
            " FROM events WHERE kind = ? ORDER BY id DESC LIMIT 1",
            (kind,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    event = dict(row)
    try:
        event["payload"] = json.loads(event["payload"]) if event["payload"] else {}
    except ValueError:
        event["payload"] = {}
    return event
