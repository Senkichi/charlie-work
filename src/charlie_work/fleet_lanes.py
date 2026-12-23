from __future__ import annotations

import datetime
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from . import layout, markdown_guard
from .config import OrchestratorConfig
from .fleet_paths import fleet_dir
from .fleet_registry import (
    RegisteredRepo,
    Unresolved,
    UnresolvedReason,
    read_fleet_registry,
)
from .fleet_stop import apply_fleet_drain_config
from .github import GitHub, GitHubLike
from .github_transport.budget_pass import emit_github_budget_pass
from .global_config import load_layered_config
from .instrumentation import log_event
from .local_issues import github_client_for
from .pass_deadline import PassDeadlineExceeded, set_pass_deadline_exceeded
from .paths import RepoNotFoundError, RuntimePaths, runtime_paths
from .repo_retirement import retired_pass_disposition, run_wind_down
from .supervise import try_acquire_supervisor_lock
from .command_result import CommandResult
from .budget_gates import budget_deferral
from .workflow import OrchestratorApp

logger = logging.getLogger(__name__)

_DEFAULT_FLEET_LANE_CONCURRENCY = 8


def _resolve_fleet_lane_concurrency(global_config: Any) -> int:
    fleet_supervisor_cfg = getattr(global_config, "fleet_supervisor", None)
    value = getattr(fleet_supervisor_cfg, "fleet_lane_concurrency", None)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return _DEFAULT_FLEET_LANE_CONCURRENCY
    return value


@dataclass(frozen=True)
class LanePolicy:
    dry_run: bool = False
    drain: bool = False
    ignore_pause: bool = False


class LaneSkip(StrEnum):
    STALE = "stale"
    RETIRED_QUIESCENT = "retired_quiescent"
    LOCK_HELD = "supervisor_lock_held"
    OPEN_FAILED = "open_failed"


@dataclass(frozen=True)
class LaneSkipped:
    repo: RegisteredRepo
    reason: LaneSkip
    unresolved: Unresolved | None = None
    error: Exception | None = field(default=None, compare=False)
    raw_config: OrchestratorConfig | None = None
    retired: bool | None = None


@dataclass(frozen=True)
class LanePorts:
    load_layered_config: Callable[..., OrchestratorConfig]
    runtime_paths: Callable[..., RuntimePaths]
    github_client_for: Callable[..., GitHubLike]
    GitHub: Callable[..., GitHubLike]
    OrchestratorApp: Callable[..., OrchestratorApp]
    try_acquire_supervisor_lock: Callable[[Path], Any]


REAL_LANE_PORTS = LanePorts(
    load_layered_config,
    runtime_paths,
    github_client_for,
    GitHub,
    OrchestratorApp,
    try_acquire_supervisor_lock,
)


LaneOpener = Callable[[RegisteredRepo, LanePolicy], "Lane | LaneSkipped"]


class _LaneLock(Protocol):
    def release(self) -> None: ...


class Lane:
    repo: RegisteredRepo
    app: OrchestratorApp
    gh: GitHubLike
    config: OrchestratorConfig
    raw_config: OrchestratorConfig
    retired: bool
    policy: LanePolicy
    fleet_state_path: Path

    def __init__(
        self,
        repo: RegisteredRepo,
        app: OrchestratorApp,
        gh: GitHubLike,
        config: OrchestratorConfig,
        *,
        policy: LanePolicy,
        fleet_state_path: Path,
        lock: _LaneLock | None = None,
        retired: bool = False,
        raw_config: OrchestratorConfig | None = None,
    ) -> None:
        self.repo = repo
        self.app = app
        self.gh = gh
        self.config = config
        self.raw_config = config if raw_config is None else raw_config
        self.retired = retired
        self.policy = policy
        self.fleet_state_path = fleet_state_path
        self._lock = lock
        self._closed = False

    @classmethod
    def adopt(
        cls,
        repo: RegisteredRepo,
        app: OrchestratorApp,
        gh: GitHubLike,
        config: OrchestratorConfig,
        *,
        policy: LanePolicy,
        fleet_state_path: Path,
        lock: _LaneLock | None = None,
        retired: bool = False,
        raw_config: OrchestratorConfig | None = None,
    ) -> Lane:
        return cls(
            repo,
            app,
            gh,
            config,
            policy=policy,
            fleet_state_path=fleet_state_path,
            lock=lock,
            retired=retired,
            raw_config=raw_config,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            emit_github_budget_pass(
                self.gh,
                self.fleet_state_path,
                pass_kind="lane",
                repo_key=self.repo.key,
            )
        except Exception:
            logger.debug(
                "Failed to record lane GitHub budget pass for %s", self.repo.key, exc_info=True
            )
        finally:
            try:
                if self._lock is not None:
                    self._lock.release()
            except Exception:
                logger.debug("Failed to release lane lock for %s", self.repo.key, exc_info=True)

    def __enter__(self) -> Lane:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def open_lane(
    repo: RegisteredRepo,
    policy: LanePolicy,
    *,
    fleet_state_path: Path,
    ports: LanePorts = REAL_LANE_PORTS,
) -> Lane | LaneSkipped:
    if repo.repo_root is None:
        return LaneSkipped(
            repo,
            LaneSkip.STALE,
            unresolved=Unresolved(UnresolvedReason.NO_REPO_ROOT, "repo_root not recorded"),
        )
    if not repo.repo_root.is_dir():
        return LaneSkipped(
            repo,
            LaneSkip.STALE,
            unresolved=Unresolved(UnresolvedReason.REPO_ROOT_MISSING, str(repo.repo_root)),
        )

    try:
        raw = ports.load_layered_config(
            repo.repo_root,
            repo.config_path,
            fleet_dir_override=repo.fleet_dir_override,
        )
    except Exception as exc:
        return LaneSkipped(repo, LaneSkip.OPEN_FAILED, error=exc)

    retired_by_key: dict[str, bool] = {}
    retired: bool | None = None
    try:
        config = replace(raw, notify=replace(raw.notify, enabled=False))
        if policy.drain:
            config = apply_fleet_drain_config(config)
        paths = ports.runtime_paths(repo.repo_root, config.runtime.state_dir)

        if retired_pass_disposition(repo.key, repo.repo_root, config, paths.root, retired_by_key):
            return LaneSkipped(
                repo,
                LaneSkip.RETIRED_QUIESCENT,
                raw_config=raw,
                retired=True,
            )
        retired = retired_by_key.get(repo.key, False)

        lock = ports.try_acquire_supervisor_lock(layout.supervisor_lock_path(paths.root))
        if lock is None:
            return LaneSkipped(
                repo,
                LaneSkip.LOCK_HELD,
                raw_config=raw,
                retired=retired,
            )

        try:
            gh = ports.github_client_for(
                repo.repo_root,
                config,
                github=ports.GitHub,
                dry_run=policy.dry_run,
            )
            app = ports.OrchestratorApp(
                repo.repo_root,
                paths,
                config,
                gh,
                dry_run=policy.dry_run,
                fleet_dir_override=repo.fleet_dir_override,
                ignore_pause=policy.ignore_pause,
            )
            return Lane.adopt(
                repo,
                app,
                gh,
                config,
                policy=policy,
                fleet_state_path=fleet_state_path,
                lock=lock,
                retired=retired,
                raw_config=raw,
            )
        except BaseException:
            lock.release()
            raise
    except Exception as exc:
        if retired is None:
            retired = retired_by_key.get(repo.key)
        return LaneSkipped(
            repo,
            LaneSkip.OPEN_FAILED,
            error=exc,
            raw_config=raw,
            retired=retired,
        )


def _run_fleet_repo_lane(
    lane: Lane,
    *,
    work_only: bool,
    limit: int | None,
    merge: bool | None,
    ensure_labels: bool,
    deadline_exceeded: Callable[[], bool] | None = None,
) -> CommandResult:
    with lane:
        sink_token = None
        try:
            sink_token = markdown_guard.bind_sink(
                lane.app.paths.state_file, lane.app.repo_root.name
            )
            if deadline_exceeded is not None and isinstance(lane.gh, GitHub):
                set_pass_deadline_exceeded(lane.gh, deadline_exceeded)

            if lane.retired:
                return CommandResult(
                    True,
                    "retired repo: wind-down (reap and verdict ingestion only)",
                    run_wind_down(lane.app),
                )

            if ensure_labels:
                try:
                    lane.app.ensure_labels()
                except Exception as exc:  # noqa: BLE001 — never block a lane
                    logger.warning("fleet label ensure failed for %s: %s", lane.repo.key, exc)

            if deadline_exceeded is not None and deadline_exceeded():
                return CommandResult(
                    True,
                    "in-pass deadline reached before lane work; deferred to next pass",
                    {"deadline_deferred": True},
                )

            if work_only:
                if budget_deferral(lane.app, "dispatch") is not None:
                    return CommandResult(
                        True,
                        "work-only dispatch deferred: GitHub budget below reserve",
                        {"budget_deferred": True},
                    )
                result = lane.app.dispatch(0 if lane.policy.drain else limit)
                if lane.config.review_dispatch.enabled:
                    if deadline_exceeded is not None and deadline_exceeded():
                        combined_data = dict(result.data)
                        combined_data["deadline_deferred"] = True
                        combined_data["dispatch_reviews"] = {"deadline_deferred": True}
                        return CommandResult(
                            result.ok,
                            f"{result.message}; review dispatch deferred: in-pass deadline",
                            combined_data,
                        )
                    review_dispatch_result = lane.app.dispatch_reviews(
                        0 if lane.policy.drain else limit
                    )
                    ok = result.ok and review_dispatch_result.ok
                    message = (
                        "work-only dispatch: "
                        f"workers={result.data.get('selected_count', 0)}, "
                        f"reviews={review_dispatch_result.data.get('selected_count', 0)}"
                    )
                    combined_data = dict(result.data)
                    combined_data["dispatch_reviews"] = review_dispatch_result.data
                    result = CommandResult(ok, message, combined_data)
                return result
            return lane.app.loop(
                0 if lane.policy.drain else limit, merge=merge, deadline_exceeded=deadline_exceeded
            )
        except PassDeadlineExceeded:
            return CommandResult(
                True,
                "in-pass deadline reached mid-lane; deferred to next pass",
                {"deadline_deferred": True},
            )
        finally:
            markdown_guard.unbind_sink(sink_token)


def _run_fleet_reap_sweep(
    *,
    fleet_dir_override: str | None = None,
    repos: tuple[str, ...] | None = None,
    dry_run: bool = False,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    fleet_state_path = layout.state_file_path(fleet_dir(override=fleet_dir_override))
    resolved_now = now if now is not None else datetime.datetime.now(datetime.UTC)
    results: dict[str, Any] = {}
    for repo in read_fleet_registry(fleet_dir_override).select(repos):
        if repo.read_retired():
            continue
        if repo.repo_root is None or not repo.repo_root.is_dir():
            continue
        try:
            config = repo.load_config()
            if isinstance(config, Unresolved):
                if config.error is not None:
                    raise config.error
                raise RepoNotFoundError(f"Repo root does not exist: {config.detail}")
            config = replace(config, notify=replace(config.notify, enabled=False))
            paths = runtime_paths(repo.repo_root, config.runtime.state_dir)
            gh = github_client_for(repo.repo_root, config, github=GitHub, dry_run=dry_run)
            app = OrchestratorApp(
                repo.repo_root,
                paths,
                config,
                gh,
                dry_run=dry_run,
                fleet_dir_override=fleet_dir_override,
            )
            try:
                sweep = app._run_review_reap_sweeps(resolved_now)
            finally:
                emit_github_budget_pass(gh, fleet_state_path, pass_kind="reap", repo_key=repo.key)
            verdict_result = sweep.get("verdict_result") or {}
            payload = {
                "repo_key": repo.key,
                "stalled_reaped": len(sweep.get("stalled") or []),
                "verdicts_recorded": len(verdict_result.get("recorded") or []),
                "verdicts_missed": len(verdict_result.get("missed") or []),
                "reconciled_verdicts": len(sweep.get("reconciled_verdicts") or []),
                "reaped_checkouts": len(sweep.get("reaped_checkouts") or []),
                "orphaned_checkouts": len(sweep.get("orphaned_checkouts") or []),
                "dry_run": dry_run,
            }
            try:
                # write-gate-exempt(issue=1934): no write_gate param; sibling raw calls remain
                log_event(fleet_state_path, "fleet_reap_sweep", payload, repo=repo.key)
            except Exception:
                logger.debug("Failed to record fleet_reap_sweep for %s", repo.key)
            results[repo.key] = payload
        except Exception as exc:  # noqa: BLE001 — one repo must not starve the round
            error_message = f"{type(exc).__name__}: {exc}"
            logger.warning("fleet reap sweep failed for %s: %s", repo.key, error_message)
            try:
                # write-gate-exempt(issue=1934): no write_gate param; sibling raw calls remain
                log_event(
                    fleet_state_path,
                    "fleet_reap_sweep",
                    {"repo_key": repo.key, "error": error_message},
                    repo=repo.key,
                    level="warning",
                )
            except Exception:
                logger.debug("Failed to record fleet_reap_sweep error for %s", repo.key)
            results[repo.key] = {"repo_key": repo.key, "error": error_message}
    return results


def _fleet_reap_sweep_loop(
    stop_event: threading.Event,
    interval_seconds: float,
    *,
    fleet_dir_override: str | None,
    repos: tuple[str, ...] | None,
    dry_run: bool,
) -> None:
    while not stop_event.wait(interval_seconds):
        try:
            _run_fleet_reap_sweep(
                fleet_dir_override=fleet_dir_override,
                repos=repos,
                dry_run=dry_run,
            )
        except Exception:  # noqa: BLE001 — the scheduler must survive a bad round
            logger.exception("fleet reap sweep round failed")


def _start_fleet_reap_scheduler(
    *,
    interval_seconds: int,
    fleet_dir_override: str | None,
    repos: tuple[str, ...] | None,
    dry_run: bool,
) -> tuple[threading.Thread, threading.Event]:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_fleet_reap_sweep_loop,
        args=(stop_event, interval_seconds),
        kwargs={
            "fleet_dir_override": fleet_dir_override,
            "repos": repos,
            "dry_run": dry_run,
        },
        name="fleet-reap-sweeps",
        daemon=True,
    )
    thread.start()
    return thread, stop_event


def _run_fleet_config_retirement_sweep(
    fleet_dir_override: str | None,
    global_config: Any,
    dry_run: bool,
    now: datetime.datetime | None,
) -> list[dict[str, Any]]:
    from .config_retirement_sweep import run_config_retirement_sweep

    config = (
        global_config if isinstance(global_config, OrchestratorConfig) else OrchestratorConfig()
    )
    try:
        return run_config_retirement_sweep(
            fleet_dir_override=fleet_dir_override,
            config=config,
            github=GitHub,
            dry_run=dry_run,
            now=now,
        )["attention"]
    except Exception:  # noqa: BLE001 — the sweep is observability+scheduling; the pass must survive it
        logger.exception("config-retirement sweep failed")
        return [
            {
                "repo_key": "fleet",
                "type": "config_retirement_error",
                "reason": "config-retirement sweep failed; see fleet log",
            }
        ]
