from __future__ import annotations

import datetime
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from . import host as _host
from . import layout
from .config import OrchestratorConfig, find_config_path
from .live_session_count import REVIEW_LANE, WORKER_LANE, count_live_sessions
from .local_suite_runner import RUNNER_STATUS_FILENAME, _GATE_DIR_NAME

logger = logging.getLogger(__name__)

RETIRED_FIELD = "retired"


@dataclass(frozen=True)
class LiveWork:
    workers: int = 0
    reviewers: int = 0
    gate_suites: int = 0

    @property
    def total(self) -> int:
        return self.workers + self.reviewers + self.gate_suites

    @property
    def quiescent(self) -> bool:
        return self.total == 0


def entry_config_path(repo_root: Path, entry: Mapping[str, Any]) -> Path | None:
    raw = entry.get("config_path")
    if not raw:
        return None
    path = Path(str(raw))
    return path if path.is_absolute() else repo_root / path


def _config_path(repo_root: Path, explicit: Path | None) -> Path | None:
    if explicit is not None and not explicit.is_absolute():
        explicit = repo_root / explicit
    return find_config_path(repo_root, explicit)


def repo_retirement_state(repo_root: Path, explicit: Path | None = None) -> bool | None:
    path: Path | None = None
    try:
        path = _config_path(repo_root, explicit)
        if path is None or not path.exists():
            return None
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - total by contract (see docstring)
        logger.warning(
            "repo retirement: could not read %s (%s)",
            path if path is not None else (explicit or repo_root),
            exc,
        )
        return None
    if raw is None:
        return False
    if not isinstance(raw, dict):
        logger.warning(
            "repo retirement: expected a YAML mapping in %s, got %s",
            path,
            type(raw).__name__,
        )
        return None
    fleet = raw.get("fleet")
    if fleet is None:
        return False
    if not isinstance(fleet, dict):
        logger.warning("repo retirement: %s: fleet must be a mapping", path)
        return None
    return bool(fleet.get(RETIRED_FIELD, False))


def entry_is_retired(entry: Mapping[str, Any]) -> bool:
    repo_root_str = entry.get("repo_root")
    if not repo_root_str:
        return False
    repo_root = Path(str(repo_root_str))
    state = repo_retirement_state(repo_root, entry_config_path(repo_root, entry))
    if state is not None:
        return state
    return bool(entry.get(RETIRED_FIELD, False))


def _running_gate_suites(state_dir: Path) -> int:
    gate_root = layout.dispatches_dir(state_dir) / _GATE_DIR_NAME
    if not gate_root.is_dir():
        return 0
    running = 0
    for pid_file in gate_root.glob(f"pr-*/{RUNNER_STATUS_FILENAME}"):
        try:
            identity = json.loads(pid_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(identity, dict):
            continue
        pid = identity.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            continue
        if _host.current().probe.is_alive(pid, identity.get("process_start_time")):
            running += 1
    return running


def _pending_session_sidecars(directory: Path) -> int:
    from .worker import iter_workers

    return len(iter_workers(directory)) if directory.exists() else 0


def repo_live_work(
    repo_root: Path,
    config: Any,
    state_dir: Path,
) -> LiveWork:
    if not isinstance(state_dir, Path):
        return LiveWork()
    sessions_dir = layout.resolve_state_child(
        config.devin.sessions_dir,
        repo_root=repo_root,
        default=layout.sessions_dir_default(state_dir),
    )
    reviews_dir = layout.resolve_state_child(
        config.review_dispatch.reviews_dir,
        repo_root=repo_root,
        default=layout.reviews_dir_default(state_dir),
    )
    state_file = layout.state_file_path(state_dir)
    workers = max(
        count_live_sessions(sessions_dir, state_file, WORKER_LANE),
        _pending_session_sidecars(sessions_dir),
    )
    reviewers = max(
        count_live_sessions(reviews_dir, state_file, REVIEW_LANE),
        _pending_session_sidecars(reviews_dir),
    )
    return LiveWork(
        workers=workers, reviewers=reviewers, gate_suites=_running_gate_suites(state_dir)
    )


def run_wind_down(app: Any, now: datetime.datetime | None = None) -> dict[str, Any]:
    import charlie_work.workflow as _wf

    resolved_now = now if now is not None else datetime.datetime.now(datetime.UTC)
    sessions_dir = app._layout.sessions_dir
    stalled = _wf._detect_and_handle_stalled_sessions(
        sessions_dir,
        app.paths.state_file,
        app.config,
        write_gate=app.write_gate,
        now=now,
    )
    reaped = _wf._classify_dead_sessions_and_update_throttle_state(
        sessions_dir,
        app.paths.state_file,
        app.gh,
        app.config,
        write_gate=app.write_gate,
        persist_inconclusive_probe_counter=False,
        now=now,
        fleet_dir_override=app.fleet_dir_override,
    )
    _wf._detect_and_handle_orphaned_workers(
        sessions_dir,
        app.paths.state_file,
        app.config,
        app.gh,
        write_gate=app.write_gate,
        fleet_dir_override=app.fleet_dir_override,
    )
    review_sweep = app._run_review_reap_sweeps(resolved_now)
    return {
        "retired": True,
        "wind_down": True,
        "stalled_reaped": len(stalled or []),
        "reaped": len(reaped or []),
        "review_sweep": {
            "stalled_reaped": len(review_sweep.get("stalled") or []),
            "recorded": len((review_sweep.get("verdict_result") or {}).get("recorded") or []),
        },
    }


def config_is_retired(config: Any) -> bool:
    fleet = getattr(config, "fleet", None)
    return bool(getattr(fleet, RETIRED_FIELD, False))


def touched_retired_flag(entry: Mapping[str, Any]) -> bool:
    repo_root = Path(str(entry["repo_root"]))
    config_path = entry_config_path(repo_root, entry) or repo_root / "orchestrator.config.yaml"
    state = repo_retirement_state(repo_root, config_path)
    return state if state is not None else bool(entry.get(RETIRED_FIELD, False))


def retired_pass_disposition(
    repo_key: str,
    repo_root: Path,
    config: Any,
    state_dir: Path,
    retired_by_key: dict[str, bool],
) -> bool:
    retired = config_is_retired(config)
    retired_by_key[repo_key] = retired
    return retired and repo_live_work(repo_root, config, state_dir).quiescent


def retired_repo_is_quiescent(repo_root: Path, config: Any, state_dir: Path) -> bool:
    try:
        return repo_live_work(repo_root, config or OrchestratorConfig(), state_dir).quiescent
    except Exception as exc:  # noqa: BLE001 - fail toward keeping the drain alive
        logger.warning("repo retirement: could not read live work for %s (%s)", repo_root, exc)
        return False
