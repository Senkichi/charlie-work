from __future__ import annotations

import datetime
import importlib.util
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Callable

from .config import (
    ApiWorkerConfig,
    ConfigError,
    FleetSupervisorConfig,
    OrchestratorConfig,
    RunnerCapacityEscalationConfig,
    SupervisorConfig,
)
from .capacity_starvation_escalation import (
    CAPACITY_STARVATION_ESCALATION_KIND,
    build_capacity_starvation_attention_entry,
    detect_capacity_starvation_escalation,
)
from .fleet_health_baseline import _filter_fleet_health_transitions, _fleet_health_state_path

from .fleet_health_baseline import _load_fleet_health_state, _save_fleet_health_state  # noqa: F401
from .fleet_health_baseline import reconcile_fleet_health_baselines  # noqa: F401
from .fleet_paths import fleet_dir, warn_fleet_dir_virtualization_on_write
from .fleet_registry import (
    FleetRegistry,
    RegisteredRepo,
    Unresolved,
    UnresolvedReason,
    _load_registry,
    count_fleet_live_sessions,
    count_fleet_runners,
    read_fleet_registry,
)
from .fleet_registry_touch import (  # noqa: F401  (deliberate re-export)
    _parse_registry_timestamp,
    _prune_stale_registry_entries,
    _touch_registry_last_seen,
)
from .fleet_lanes import (
    Lane,
    LaneOpener,
    LanePolicy,
    LaneSkip,
    LaneSkipped,
    REAL_LANE_PORTS,
    open_lane,
)

from .fleet_lanes import (  # noqa: F401  (deliberate re-export)
    _DEFAULT_FLEET_LANE_CONCURRENCY,
    _fleet_reap_sweep_loop,
    _resolve_fleet_lane_concurrency,
    _run_fleet_config_retirement_sweep,
    _run_fleet_reap_sweep,
    _run_fleet_repo_lane,
    _start_fleet_reap_scheduler,
)
from .fleet_pause import fleet_pause_pending
from .fleet_stop import (
    FleetStopState,
    fleet_stop_pending,
    supervise_loop_interrupted_result,
)

from .foreman_pass_spawn import (  # noqa: F401  (deliberate re-export)
    _foreman_pass_cadence,
    _foremen_present,
    _maybe_start_foreman_pass,
)
from . import harness_auth_block, launchd_probe, layout
from .github import GitHub, GitHubError
from .global_config import (
    config_layer_paths,
    describe_config_file,
    load_fleet_global_config,
    load_layered_config,
    peek_runtime_state_dir,
)
from .instrumentation import log_event
from .main_sync import format_pass_lines, health_entries, run_main_sync_pass
from .notify import AttentionDigest, AttentionEntry, emit_digest
from .notify_freshness import (
    check_notify_digest_freshness,
    report_notify_resolution,
    resolve_fleet_notify,
)
from .paths import runtime_paths, worktree_roots
from .pending_sync import BOOT_SYNC_EXIT_REASON, boot_sync_restart_result
from .pending_sync import heal_pending_sync_at_boot
from .repo_retirement import retired_repo_is_quiescent
from .venv_anchor import verify_interpreter_anchored_editables
from .ci_fleet_anchor import ci_fleet_provenance_payload, ci_fleet_provenance_snapshot
from .ci_fleet_provisioning_client import ProvisioningGitHubClient
from .supervise import (
    LocalSnapshot,
    orchestrator_root,
    read_head_sha,
    record_zero_pass_streak,
    self_deploy,
    supervisor_runtime_paths,
    take_snapshot,
    try_acquire_supervisor_lock,
)
from ci_fleet.charlie_work_adapter import (
    FleetTotals,
    ScaleAction,
    UNATTENDED_ALLOCATION_SOURCE,
    decide_autoscale,
    is_in_cooldown,
    is_pool_idle_for_minutes,
    observe_runner_pool,
    provision_runner,
    record_scale_event,
    run_allocation_pass,
    save_allocation_skip,
    scale_down_idle_runners,
)
from ci_fleet.github import GitHubClient

from .state import utc_now
from .subprocess_runner import RunResult, no_console_window_kwargs, run_captured
from .preflight import PreflightPaths, run_preflight
from .supervise_loop import (
    DEFAULT_MAX_RELAUNCHES,
    EXIT_FLEET_PAUSED,
    EXIT_RESTART_REQUESTED,
    PREFLIGHT_REFUSAL_EXIT_CODE,
    SuperviseLoopResult,
    run_supervise_relaunch_loop,
)
from .supervisor_lifecycle import (
    detect_prior_abnormal_exit,
    detect_wedge_kill_loop,
    is_exit_alertable,
    record_fleet_pass_completed,
    record_prior_abnormal_exit,
    record_supervisor_exit,
    record_supervisor_started,
    record_wedge_kill_loop,
    supervisor_heartbeat_path,
    update_supervisor_heartbeat,
)
from .wedge_watchdog import WedgeWatchdog
from .command_result import CommandResult
from .workflow import DEFERRED_BY_CONCURRENCY_REASON_PREFIX

logger = logging.getLogger(__name__)

_CI_FLEET_WORKTREE_DIRTY_KIND = "ci_fleet_worktree_dirty"
_CI_FLEET_STATUS_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class _CiFleetDirtyCheck:
    is_dirty: bool
    repo_root: Path | None = None
    dirty_paths: tuple[str, ...] = ()
    reason: str | None = None


def _ci_fleet_module_path() -> Path | None:
    spec = importlib.util.find_spec("ci_fleet")
    if spec is None or not spec.origin:
        return None
    return Path(spec.origin).resolve()


_SITE_PACKAGE_DIRS = frozenset({"site-packages", "dist-packages"})


def _is_under_site_packages(path: Path) -> bool:
    return any(parent.name in _SITE_PACKAGE_DIRS for parent in path.parents)


def _ci_fleet_worktree_dirty(module_file: Path | None = None) -> _CiFleetDirtyCheck:
    if module_file is None:
        module_file = _ci_fleet_module_path()
    if module_file is None:
        return _CiFleetDirtyCheck(
            is_dirty=False,
            reason="ci_fleet has no resolvable module origin",
        )

    if _is_under_site_packages(module_file):
        return _CiFleetDirtyCheck(
            is_dirty=False,
            reason=(
                f"ci_fleet is a wheel install under site-packages at "
                f"{module_file}; editable-source dirty check does not apply"
            ),
        )

    repo_root: Path | None = None
    for parent in module_file.parents:
        if (parent / ".git").exists():
            repo_root = parent
            break
    if repo_root is None:
        return _CiFleetDirtyCheck(
            is_dirty=False,
            reason=f"no .git found above {module_file}",
        )

    result = run_captured(
        ["git", "status", "--porcelain", "--", "src/"],
        cwd=repo_root,
        timeout_seconds=_CI_FLEET_STATUS_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return _CiFleetDirtyCheck(
            is_dirty=False,
            repo_root=repo_root,
            reason=f"git status failed: {result.error or result.stderr}",
        )

    dirty_paths = tuple(line for line in result.stdout.splitlines() if line.strip())
    if dirty_paths:
        return _CiFleetDirtyCheck(
            is_dirty=True,
            repo_root=repo_root,
            dirty_paths=dirty_paths,
        )
    return _CiFleetDirtyCheck(is_dirty=False, repo_root=repo_root)


def run_allocation_pass_with_ci_fleet_guard(
    gh: GitHubClient,
    allocation: Any,
    *,
    managed_root_fallback: str,
    fleet_dir_override: str | None,
    state_path: Path | None,
    dry_run: bool,
    source: str,
    full_pass_interval_seconds: int,
) -> tuple[Any, _CiFleetDirtyCheck]:
    dirty_check = _ci_fleet_worktree_dirty()
    force_dry_run = dry_run
    if dirty_check.is_dirty:
        dirty_paths_text = "; ".join(dirty_check.dirty_paths)
        reason = (
            f"ci_fleet dependency tree at {dirty_check.repo_root} has uncommitted "
            f"changes; refusing to actuate runners: {dirty_paths_text}"
        )
        logger.warning("Runner allocation guard: %s", reason)
        if state_path is not None:
            log_event(
                state_path,
                _CI_FLEET_WORKTREE_DIRTY_KIND,
                {
                    "ci_fleet_root": str(dirty_check.repo_root),
                    "dirty_paths": list(dirty_check.dirty_paths),
                    "dry_run_forced": True,
                    "source": source,
                },
            )
        force_dry_run = True

    result = run_allocation_pass(
        gh,
        allocation,
        managed_root_fallback=managed_root_fallback,
        fleet_dir_override=fleet_dir_override,
        state_path=state_path,
        dry_run=force_dry_run,
        source=source,
        full_pass_interval_seconds=full_pass_interval_seconds,
    )
    return result, dirty_check


@dataclass(frozen=True)
class ApiWorkerFleetReport:
    provider: str
    today_usd: float
    lifetime_usd: float
    cap_usd: float
    live: int
    enabled_k: int
    enabled_m: int

    def format_line(self) -> str:
        return (
            f"api-worker: {self.provider}, "
            f"${self.today_usd:.2f} today / ${self.lifetime_usd:.2f} lifetime "
            f"of ${self.cap_usd:.2f}, {self.live} live, "
            f"enabled {self.enabled_k}/{self.enabled_m} repos"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "today_usd": self.today_usd,
            "lifetime_usd": self.lifetime_usd,
            "cap_usd": self.cap_usd,
            "live": self.live,
            "enabled_k": self.enabled_k,
            "enabled_m": self.enabled_m,
            "line": self.format_line(),
        }


def _api_worker_configured(config: OrchestratorConfig) -> bool:
    return config.api_worker != ApiWorkerConfig()


def _typed_registry(fleet_dir_override: str | None) -> FleetRegistry:
    path = layout.fleet_registry_path(override=fleet_dir_override)
    return FleetRegistry.from_mapping(
        _load_registry(path), path=path, fleet_dir_override=fleet_dir_override
    )


def compute_api_worker_fleet_report(
    *,
    fleet_dir_override: str | None = None,
    preloaded_configs: dict[str, OrchestratorConfig] | None = None,
    now: datetime.datetime | None = None,
) -> ApiWorkerFleetReport | None:
    from datetime import UTC, datetime

    from .api_budget import budget_status, ledger_path, load_ledger
    from .worker import iter_workers

    registry = _typed_registry(fleet_dir_override)
    if not registry.repos:
        return None

    enabled_k = 0
    configured_m = 0
    representative: tuple[str, OrchestratorConfig, RegisteredRepo] | None = None

    repo_configs: dict[str, tuple[Path, OrchestratorConfig, RegisteredRepo]] = {}

    for repo in registry.repos:
        repo_root = repo.repo_root
        if repo_root is None or not repo_root.is_dir():
            continue
        config = preloaded_configs.get(repo.key) if preloaded_configs else None
        if config is None:
            loaded = repo.load_config()
            if isinstance(loaded, Unresolved):
                continue
            config = loaded
        if config is None:
            continue
        repo_configs[repo.key] = (repo_root, config, repo)
        if not _api_worker_configured(config):
            continue
        configured_m += 1
        if config.api_worker.enabled:
            enabled_k += 1
            if representative is None:
                representative = (repo.key, config, repo)
        elif representative is None:
            representative = (repo.key, config, repo)

    if configured_m == 0:
        return None

    assert representative is not None
    _, rep_config, rep_repo = representative
    provider_name = rep_config.api_worker.provider

    rep_state_dir = rep_repo.state_dir
    today_usd = 0.0
    lifetime_usd = 0.0
    cap_usd = rep_config.api_worker.budget.lifetime_usd
    if rep_state_dir is not None:
        try:
            ledger_file = ledger_path(rep_state_dir)
            ledger = load_ledger(ledger_file)
            resolved_now = now if now is not None else datetime.now(UTC)
            today = resolved_now.strftime("%Y-%m-%d")
            status = budget_status(ledger, rep_config.api_worker.budget, today)
            today_usd = status.spent_today_usd
            lifetime_usd = status.lifetime_spent_usd
        except Exception:
            pass

    live = 0
    for repo in registry.repos:
        state_dir = repo.state_dir
        if state_dir is None:
            continue
        repo_data = repo_configs.get(repo.key)
        if repo_data is None:
            continue
        repo_root, config, _ = repo_data
        sessions_dir = layout.resolve_state_child(
            config.devin.sessions_dir,
            repo_root=repo_root,
            default=layout.sessions_dir_default(state_dir),
        )
        if not sessions_dir.is_dir():
            continue
        try:
            for w in iter_workers(sessions_dir):
                if w.adapter_kind == "api" and w.is_alive():
                    live += 1
        except Exception:
            pass

    return ApiWorkerFleetReport(
        provider=provider_name,
        today_usd=today_usd,
        lifetime_usd=lifetime_usd,
        cap_usd=cap_usd,
        live=live,
        enabled_k=enabled_k,
        enabled_m=configured_m,
    )


def _run_fleet_allocation_prologue(
    fleet_dir_override: str | None,
    global_config: Any,
    dry_run: bool,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    allocation = getattr(global_config, "runner_allocation", None)

    logger.info(
        "Fleet allocation prologue: entered (enabled=%s, budget=%s, managed_root=%s, "
        "fleet_dir=%s, dry_run=%s)",
        getattr(allocation, "enabled", None),
        getattr(allocation, "max_running_runners", None),
        getattr(allocation, "managed_root", None) or "(unset)",
        fleet_dir(override=fleet_dir_override),
        dry_run,
    )

    def skipped(reason: str) -> list[dict[str, Any]]:
        events.append(
            {
                "repo_key": "fleet",
                "type": "runner_allocation_skipped",
                "reason": reason,
            }
        )
        return events

    if global_config is None:
        logger.info("Fleet allocation prologue: not run — no global fleet config was supplied")
        return events
    if allocation is None:
        logger.warning(
            "Fleet allocation prologue: config object has no runner_allocation "
            "section (%s); allocation cannot run in this process",
            type(global_config).__name__,
        )
        return skipped(
            f"config object has no runner_allocation section ({type(global_config).__name__})"
        )
    if not allocation.enabled:
        logger.info(
            "Fleet allocation prologue: not run — runner_allocation.enabled is false "
            "in the resolved config (fleet dir: %s)",
            fleet_dir(override=fleet_dir_override),
        )
        return events

    registry = _typed_registry(fleet_dir_override)
    anchor_root: Path | None = None
    for repo in registry.repos:
        candidate = repo.repo_root
        if candidate is not None and candidate.is_dir():
            anchor_root = candidate
            break

    resolved_fleet_dir = fleet_dir(override=fleet_dir_override)
    fleet_state_path = layout.state_file_path(resolved_fleet_dir)

    full_pass_interval_seconds = getattr(
        getattr(global_config, "supervisor", None),
        "full_pass_interval_seconds",
        SupervisorConfig().full_pass_interval_seconds,
    )

    if anchor_root is None:
        logger.info("Fleet allocation prologue: no usable repo root in registry, skipping")
        if not dry_run:
            save_allocation_skip(
                fleet_dir(override=fleet_dir_override),
                source=UNATTENDED_ALLOCATION_SOURCE,
                full_pass_interval_seconds=full_pass_interval_seconds,
                skip_reason="no usable repo root in the fleet registry",
            )
        return skipped("no usable repo root in the fleet registry")

    runtime = getattr(global_config, "runtime", None)
    runner_scaling = getattr(global_config, "runner_scaling", None)
    gh = GitHub(repo_root=anchor_root, runtime=runtime, dry_run=False)

    warn_fleet_dir_virtualization_on_write(
        resolved_fleet_dir, context="writing fleet allocation events"
    )

    result, dirty_check = run_allocation_pass_with_ci_fleet_guard(
        gh.ci_fleet_client(),
        allocation,
        managed_root_fallback=getattr(runner_scaling, "managed_root", "") or "",
        fleet_dir_override=fleet_dir_override,
        state_path=fleet_state_path,
        dry_run=dry_run,
        source=UNATTENDED_ALLOCATION_SOURCE,
        full_pass_interval_seconds=full_pass_interval_seconds,
    )

    if dirty_check.is_dirty:
        dirty_paths_text = "; ".join(dirty_check.dirty_paths)
        reason = (
            f"ci_fleet dependency tree at {dirty_check.repo_root} has uncommitted "
            f"changes; refusing to actuate runners: {dirty_paths_text}"
        )
        events.append(
            {
                "repo_key": "fleet",
                "type": _CI_FLEET_WORKTREE_DIRTY_KIND,
                "reason": reason,
                "ci_fleet_root": str(dirty_check.repo_root),
                "dry_run_forced": True,
            }
        )

    if result.error:
        logger.warning("Fleet allocation prologue: %s", result.error)
        events.append(
            {
                "repo_key": "fleet",
                "type": "runner_allocation_error",
                "error": result.error,
            }
        )
        return events

    if result.skipped:
        reason = (
            "; ".join(result.notes)
            if result.notes
            else (
                "delegated allocation pass declined (reason not exposed on AllocationPassResult)"
            )
        )
        logger.info("Fleet allocation prologue: skipped - %s", reason)
        log_event(
            fleet_state_path,
            "runner_allocation_skipped",
            {"reason": reason, "source": UNATTENDED_ALLOCATION_SOURCE, "dry_run": dry_run},
        )
        return skipped(reason)

    logger.info(
        "Fleet allocation prologue: started=%d parked=%d notes=%d (budget=%d, managed_root=%s)",
        result.started,
        result.parked,
        len(result.notes),
        allocation.max_running_runners,
        allocation.managed_root or getattr(runner_scaling, "managed_root", "") or "(unset)",
    )

    if result.started or result.parked or result.notes:
        events.append(
            {
                "repo_key": "fleet",
                "type": "runner_allocation",
                "started": result.started,
                "parked": result.parked,
                "budget": result.plan.budget if result.plan else 0,
                "notes": list(result.notes),
                "dry_run": dry_run,
            }
        )

    for slot in result.results:
        if not slot.ok:
            events.append(
                {
                    "repo_key": "fleet",
                    "type": "runner_allocation_slot_error",
                    "runner": slot.change.runner_name,
                    "action": slot.change.action.value,
                    "message": slot.message,
                }
            )

    escalation_config = getattr(global_config, "runner_capacity_escalation", None)
    if (
        escalation_config is not None
        and isinstance(escalation_config, RunnerCapacityEscalationConfig)
        and result.plan is not None
    ):
        events.extend(
            detect_capacity_starvation_escalation(
                result.plan,
                fleet_dir_override=fleet_dir_override,
                fleet_state_path=fleet_state_path,
                escalation_config=escalation_config,
                dry_run=dry_run,
            )
        )

    return events


def _run_fleet_autoscale_prologue(
    fleet_dir_override: str | None,
    global_config: Any,
    dry_run: bool,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    runners_config = getattr(global_config, "runners", None)
    if not runners_config or not getattr(runners_config, "fleet_autoscale_prologue", False):
        return events

    runner_scaling = getattr(global_config, "runner_scaling", None)
    if not runner_scaling or not runner_scaling.enabled:
        logger.info("Fleet autoscale prologue: runner_scaling not enabled, skipping")
        return events

    registry = _typed_registry(fleet_dir_override)

    representative_repo = None
    for repo in registry.repos:
        repo_root = repo.repo_root
        if repo_root is None or not repo_root.exists():
            continue

        config = repo.load_config()
        if isinstance(config, Unresolved):
            if config.error is None or isinstance(config.error, (ConfigError, GitHubError)):
                continue
            raise config.error
        if config.runner_scaling.enabled:
            representative_repo = (repo.key, repo_root, config)
            break

    if not representative_repo:
        logger.info("Fleet autoscale prologue: no repo with runner_scaling enabled found")
        return events

    repo_key, repo_root, config = representative_repo

    total_runners, total_busy_runners, skipped_repos = count_fleet_runners(
        fleet_dir_override, runtime=config.runtime
    )
    fleet_totals = FleetTotals(
        total_runners=total_runners,
        total_busy_runners=total_busy_runners,
    )

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    gh = GitHub(repo_root=repo_root, runtime=config.runtime, dry_run=dry_run)

    state = observe_runner_pool(
        gh.ci_fleet_client(), config.runner_scaling, state_dir=paths.root, dry_run=dry_run
    )

    in_cooldown = is_in_cooldown(paths.root, config.runner_scaling.cooldown_minutes)
    is_idle_for_duration = is_pool_idle_for_minutes(
        paths.root, config.runner_scaling.idle_scale_down_minutes
    )

    decision = decide_autoscale(
        state,
        config.runner_scaling,
        fleet_totals=fleet_totals,
        in_cooldown=in_cooldown,
        is_idle_for_duration=is_idle_for_duration,
    )

    logger.info(
        f"Fleet autoscale prologue: decision={decision.action.value}({decision.count}) reason={decision.reason}"
    )

    if dry_run:
        events.append(
            {
                "repo_key": "fleet",
                "type": "autoscale_decision",
                "action": decision.action.value,
                "count": decision.count,
                "reason": decision.reason,
                "dry_run": True,
            }
        )
        return events

    if decision.action == ScaleAction.UP:
        result = provision_runner(
            ProvisioningGitHubClient(gh),
            config.runner_scaling,
            state.busy_runners,
            dry_run=False,
            reserved_threads=config.runner_allocation.reserved_threads,
            threads_per_slot=config.runner_allocation.threads_per_slot,
        )
        if result.ok:
            record_scale_event(paths.root, "up")
            events.append(
                {
                    "repo_key": repo_key,
                    "type": "autoscale_up",
                    "runner_name": result.runner_name,
                    "reason": decision.reason,
                }
            )
        else:
            events.append(
                {
                    "repo_key": repo_key,
                    "type": "autoscale_error",
                    "action": "up",
                    "error": result.error,
                    "reason": decision.reason,
                }
            )
    elif decision.action == ScaleAction.DOWN:
        managed_root = Path(config.runner_scaling.managed_root)
        if managed_root.exists():
            removed_count, errors = scale_down_idle_runners(
                managed_root,
                config.runner_scaling.runner_dir_prefix,
                ProvisioningGitHubClient(gh),
                config.runner_scaling,
                paths.root,
                dry_run=False,
            )
            events.append(
                {
                    "repo_key": repo_key,
                    "type": "autoscale_down",
                    "removed_count": removed_count,
                    "errors": errors,
                    "reason": decision.reason,
                }
            )
        else:
            events.append(
                {
                    "repo_key": repo_key,
                    "type": "autoscale_error",
                    "action": "down",
                    "error": f"managed_root does not exist: {managed_root}",
                    "reason": decision.reason,
                }
            )

    return events


def _extract_attention_events(
    repo_key: str,
    result: CommandResult,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    data = result.data

    stalled = data.get("stalled", [])
    for stall in stalled:
        events.append(
            {
                "repo_key": repo_key,
                "type": "stalled",
                "session_id": stall.get("session_id"),
                "issue_number": stall.get("issue_number"),
                "reason": stall.get("reason"),
            }
        )

    errors = data.get("errors", [])
    for error in errors:
        events.append(
            {
                "repo_key": repo_key,
                "type": "error",
                "pr": error.get("pr"),
                "issue_number": error.get("issue") or error.get("pr"),
                "error": error.get("error"),
            }
        )

    launch_failures = _collect_launch_failures(repo_key, data)
    events.extend(launch_failures)

    averted = data.get("live_worker_redispatch_averted", [])
    if not averted and "dispatch" in data:
        averted = data["dispatch"].get("live_worker_redispatch_averted", [])
    for event in averted:
        events.append(
            {
                "repo_key": repo_key,
                "type": "live_worker_redispatch_averted",
                "issue_number": event.get("issue_number"),
                "reason": event.get("probe_result"),
                "pid": event.get("pid"),
                "adapter_kind": event.get("adapter_kind", "unknown"),
            }
        )
    verdict_events = _collect_review_verdict_events(repo_key, data)
    events.extend(verdict_events)

    events.extend(_collect_escalated_label_repair_events(repo_key, data))

    health_transitions = data.get("health_transitions", [])
    for transition in health_transitions:
        events.append(
            {
                "repo_key": repo_key,
                "type": "health_transition",
                "session_id": transition.get("session_id"),
                "from_state": transition.get("from_state"),
                "to_state": transition.get("to_state"),
            }
        )

    skip_reasons = _collect_skip_reasons(data)
    for reason in sorted(skip_reasons):
        events.append(
            {
                "repo_key": repo_key,
                "type": "skipped",
                "reason": reason,
            }
        )

    return events


_SKIP_REASONS = frozenset({"state_lock_busy", "supervisor_lock_held", "graphql_rate_limit"})


def _collect_skip_reasons(data: Any) -> set[str]:
    reasons: set[str] = set()
    _add_skip_reasons(data, reasons)
    for sub_key in ("intake", "dispatch", "dispatch_rework", "dispatch_reviews"):
        sub_data = data.get(sub_key) if isinstance(data, dict) else None
        if isinstance(sub_data, dict):
            _add_skip_reasons(sub_data, reasons)
    return reasons


def _add_skip_reasons(data: dict[str, Any], reasons: set[str]) -> None:
    skip_reason = data.get("reason") or data.get("deferred_reason")
    if data.get("pass_skipped") or data.get("state_lock_busy") or skip_reason in _SKIP_REASONS:
        reasons.add(skip_reason or "state_lock_busy")


def _collect_escalated_label_repair_events(repo_key: str, data: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        return events
    for source in (data, data.get("dispatch_reviews")):
        if not isinstance(source, dict):
            continue
        repaired = source.get("escalated_labels_repaired")
        if not isinstance(repaired, dict):
            continue
        errored = repaired.get("errored") or []
        failures = repaired.get("failures") or []
        if not isinstance(errored, list) or not isinstance(failures, list):
            continue
        if not errored and not failures:
            continue
        events.append(
            {
                "repo_key": repo_key,
                "issue_number": (errored or failures)[0],
                "type": "escalated_label_repair_error",
                "error": (
                    "escalated-label repair edge still owed -- "
                    f"{len(errored)} unreachable {errored}, "
                    f"{len(failures)} not applied {failures}"
                ),
            }
        )
    return events


def _collect_review_verdict_events(repo_key: str, data: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if isinstance(data, dict):
        _add_review_verdict_events(repo_key, data, events)
        sub_data = data.get("dispatch_reviews")
        if isinstance(sub_data, dict):
            _add_review_verdict_events(repo_key, sub_data, events)
    return events


def _add_review_verdict_events(
    repo_key: str,
    data: dict[str, Any],
    events: list[dict[str, Any]],
) -> None:
    for verdict in data.get("recorded_verdicts", []):
        if not isinstance(verdict, dict):
            continue
        events.append(
            {
                "repo_key": repo_key,
                "type": "review_verdict_recorded",
                "issue_number": verdict.get("issue") or verdict.get("pr"),
                "pr": verdict.get("pr"),
                "decision": verdict.get("decision"),
            }
        )

    for verdict in data.get("missed_verdicts", []):
        if not isinstance(verdict, dict):
            continue
        event: dict[str, Any] = {
            "repo_key": repo_key,
            "type": "review_verdict_missed",
            "issue_number": verdict.get("issue") or verdict.get("pr"),
            "pr": verdict.get("pr"),
            "reason": verdict.get("reason", "verdict not recorded"),
        }
        cause = verdict.get("cause")
        if cause is not None:
            event["cause"] = cause
        detail = verdict.get("detail")
        if detail is not None:
            event["detail"] = detail
        events.append(event)


def _collect_launch_failures(repo_key: str, data: Any) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    if isinstance(data, dict):
        _add_launch_failures(repo_key, data, failures)
        for sub_key in ("dispatch", "dispatch_rework", "dispatch_reviews"):
            sub_data = data.get(sub_key)
            if isinstance(sub_data, dict):
                _add_launch_failures(repo_key, sub_data, failures)
    return failures


def _add_launch_failures(
    repo_key: str,
    data: dict[str, Any],
    failures: list[dict[str, Any]],
) -> None:
    failures_map = data.get("failures")
    if isinstance(failures_map, dict):
        for key, error in failures_map.items():
            if not isinstance(error, str):
                continue
            if error.startswith(DEFERRED_BY_CONCURRENCY_REASON_PREFIX):
                continue
            try:
                issue_number = int(key)
            except (TypeError, ValueError):
                continue
            failures.append(
                {
                    "repo_key": repo_key,
                    "type": "error",
                    "issue_number": issue_number,
                    "error": error,
                }
            )

    failed_list = data.get("failed")
    if isinstance(failed_list, list):
        for entry in failed_list:
            if not isinstance(entry, dict):
                continue
            error = entry.get("error")
            if not error:
                continue
            event: dict[str, Any] = {
                "repo_key": repo_key,
                "type": "error",
                "error": error,
            }
            issue_number = entry.get("issue") or entry.get("issue_number")
            pr = entry.get("pr")
            if issue_number is not None:
                try:
                    event["issue_number"] = int(issue_number)
                except (TypeError, ValueError):
                    pass
            if pr is not None:
                try:
                    event["pr"] = int(pr)
                except (TypeError, ValueError):
                    pass
            if "issue_number" in event or "pr" in event:
                failures.append(event)


_PERSISTENT_HEALTH_EVENT_TYPES = frozenset({"stalled", "error", "health_transition"})


def _emit_fleet_transition(
    notify_config: Any,
    entry: AttentionEntry,
    fleet_dir_override: str | None,
    *,
    persistent: bool = True,
) -> None:
    state_file = _fleet_health_state_path(fleet_dir_override)
    persistent_mask = [persistent] if persistent is not None else None
    filtered = _filter_fleet_health_transitions(
        [entry], state_file, persistent_mask=persistent_mask
    )
    if not filtered:
        return
    digest = AttentionDigest(
        generated_at=utc_now(),
        repo="fleet",
        transitions=tuple(filtered),
    )
    emit_digest(notify_config, digest)


def _build_fleet_attention_digest(
    attention_events: list[dict[str, Any]],
    state_file: Path | None = None,
    observed_repo_keys: frozenset[str] | None = None,
    registered_repo_keys: frozenset[str] | None = None,
) -> AttentionDigest:
    entries: list[AttentionEntry] = []
    persistent_mask: list[bool] = []
    for event in attention_events:
        event_type = event["type"]
        is_persistent = event_type in _PERSISTENT_HEALTH_EVENT_TYPES
        if event_type == "stalled":
            entries.append(
                AttentionEntry(
                    issue_number=event.get("issue_number") or -1,
                    adapter_kind=event["repo_key"],
                    health="STALLED",
                    previous_health=None,
                    last_log_line=event.get("reason"),
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "error":
            entries.append(
                AttentionEntry(
                    issue_number=event.get("issue_number") or event.get("pr") or -1,
                    adapter_kind=event["repo_key"],
                    health="ERROR",
                    previous_health=None,
                    last_log_line=event.get("error"),
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "health_transition":
            entries.append(
                AttentionEntry(
                    issue_number=-1,
                    adapter_kind=event["repo_key"],
                    health=event.get("to_state") or "UNKNOWN",
                    previous_health=event.get("from_state"),
                    last_log_line=None,
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "skipped":
            entries.append(
                AttentionEntry(
                    issue_number=-1,
                    adapter_kind=event["repo_key"],
                    health="SKIPPED",
                    previous_health=None,
                    last_log_line=event.get("reason"),
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "live_worker_redispatch_averted":
            entries.append(
                AttentionEntry(
                    issue_number=event.get("issue_number") or -1,
                    adapter_kind=event.get("adapter_kind", event["repo_key"]),
                    health="DISPATCH_AVERTED",
                    previous_health=None,
                    last_log_line=event.get("reason"),
                    pid=event.get("pid"),
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "review_verdict_recorded":
            entries.append(
                AttentionEntry(
                    issue_number=event.get("issue_number") or event.get("pr") or -1,
                    adapter_kind=event["repo_key"],
                    health="OK",
                    previous_health=None,
                    last_log_line=f"{event.get('decision')} recorded for PR {event.get('pr')}",
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "review_verdict_missed":
            entries.append(
                AttentionEntry(
                    issue_number=event.get("issue_number") or event.get("pr") or -1,
                    adapter_kind=event["repo_key"],
                    health="ERROR",
                    previous_health=None,
                    last_log_line=event.get("detail") or event.get("reason"),
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "runner_allocation":
            continue
        elif event_type == CAPACITY_STARVATION_ESCALATION_KIND:
            entries.append(build_capacity_starvation_attention_entry(event))
            persistent_mask.append(False)
        else:
            entries.append(
                AttentionEntry(
                    issue_number=event.get("issue_number") or event.get("pr") or -1,
                    adapter_kind=event.get("repo_key", "fleet"),
                    health="ERROR" if "error" in event_type else "INFO",
                    previous_health=None,
                    last_log_line=event.get("error") or event.get("reason") or event_type,
                    pid=event.get("pid"),
                )
            )
            persistent_mask.append(is_persistent)

    if state_file is not None:
        entries = _filter_fleet_health_transitions(
            entries,
            state_file,
            persistent_mask=persistent_mask,
            observed_repo_keys=observed_repo_keys,
            registered_repo_keys=registered_repo_keys,
        )

    return AttentionDigest(
        generated_at=utc_now(),
        repo="fleet",
        transitions=tuple(entries),
    )


def _lane_failure_state_path(repo_root: Path, entry: dict[str, Any]) -> Path:
    state_dir_str = entry.get("state_dir")
    state_root = Path(state_dir_str) if state_dir_str else layout.default_state_root(repo_root)
    return layout.state_file_path(state_root)


def _record_lane_failure_event(
    repo_root: Path,
    repo_key: str,
    entry: dict[str, Any],
    error_message: str,
) -> None:
    state_path = _lane_failure_state_path(repo_root, entry)
    log_event(
        state_path,
        "fleet_pass_config_error",
        {"repo_key": repo_key, "error": error_message},
        repo=repo_key,
    )


def _fleet_notify_config(global_config: Any) -> Any:
    notify_config = getattr(global_config, "notify", None) if global_config else None
    if notify_config is None:
        return None
    state_dir = getattr(getattr(global_config, "runtime", None), "state_dir", "")
    state_root = supervisor_runtime_paths(state_dir or layout.DEFAULT_STATE_DIR).root
    return resolve_fleet_notify(notify_config, state_root)


_LANE_DRAIN_GRACE_SECONDS = 30.0


def fleet_loop(
    fleet_dir_override: str | None = None,
    global_config: Any = None,
    *,
    repos: tuple[str, ...] | None = None,
    limit: int | None = None,
    merge: bool | None = None,
    dry_run: bool = False,
    work_only: bool = False,
    ensure_labels: bool = False,
    drain: bool = False,
    now: datetime.datetime | None = None,
    deadline_seconds: int | None = None,
    pass_clock: Callable[[], float] = time.monotonic,
    ignore_pause: bool = False,
    lane_opener: LaneOpener | None = None,
) -> CommandResult:
    pass_started_at = pass_clock()

    def _deadline_exceeded() -> bool:
        if not deadline_seconds or deadline_seconds <= 0:
            return False
        return (pass_clock() - pass_started_at) >= deadline_seconds

    if now is None:
        now = datetime.datetime.now(datetime.UTC)

    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    registry = read_fleet_registry(fleet_dir_override)
    selected = registry.select(repos)

    per_repo_results: dict[str, CommandResult] = {}
    attention_events: list[dict[str, Any]] = []
    observed_repo_keys: set[str] = set()
    orphan_sweep_calls = 0
    loaded_configs: dict[str, OrchestratorConfig] = {}
    retired_by_key: dict[str, bool] = {}
    retired_quiescent_keys: list[str] = []

    resolved_fleet_dir = fleet_dir(override=fleet_dir_override)
    fleet_state_path = layout.state_file_path(resolved_fleet_dir)
    policy = LanePolicy(dry_run=dry_run, drain=drain, ignore_pause=ignore_pause)
    opener = lane_opener or partial(
        open_lane,
        fleet_state_path=fleet_state_path,
        ports=REAL_LANE_PORTS,
    )

    notify_config = _fleet_notify_config(global_config)
    if notify_config is not None and getattr(notify_config, "enabled", False):
        check_notify_digest_freshness(notify_config, fleet_state_path)

    attention_events.extend(
        _run_fleet_config_retirement_sweep(fleet_dir_override, global_config, dry_run, now)
    )

    stale_keys: list[str] = []

    deferred_repo_keys: list[str] = []
    deferred_autoscale_prologue = False
    deadline_partial_repo_keys: list[str] = []
    touched_repo_keys: list[str] = []

    if not work_only:
        harness_auth_block.run_fleet_pass(
            global_config, fleet_dir_override, notify_config, dry_run
        )
        allocation_lane_start = pass_clock()
        attention_events.extend(
            _run_fleet_allocation_prologue(fleet_dir_override, global_config, dry_run)
        )
        logger.info(
            "fleet pass lane elapsed: lane=allocation_prologue elapsed_seconds=%.1f",
            pass_clock() - allocation_lane_start,
        )
        if _deadline_exceeded():
            deferred_autoscale_prologue = True
        else:
            autoscale_lane_start = pass_clock()
            autoscale_events = _run_fleet_autoscale_prologue(
                fleet_dir_override, global_config, dry_run
            )
            attention_events.extend(autoscale_events)
            logger.info(
                "fleet pass lane elapsed: lane=autoscale_prologue elapsed_seconds=%.1f",
                pass_clock() - autoscale_lane_start,
            )

    def _record_repo_lane_error(repo: RegisteredRepo, exc: Exception) -> None:
        error_message = f"{type(exc).__name__}: {exc}"
        per_repo_results[repo.key] = CommandResult(
            False, f"fleet pass error: {error_message}", {"errored": True}
        )
        try:
            raise exc
        except Exception:
            logger.exception("Error processing repo %s", repo.key)
        attention_events.append({"repo_key": repo.key, "type": "error", "error": error_message})
        if repo.repo_root is not None:
            _record_lane_failure_event(
                repo.repo_root,
                repo.key,
                {"state_dir": str(repo.state_dir)} if repo.state_dir is not None else {},
                error_message,
            )

    lane_concurrency = max(1, min(len(selected), _resolve_fleet_lane_concurrency(global_config)))
    outstanding: dict[Future[CommandResult], tuple[RegisteredRepo, float]] = {}

    def _wait_budget() -> float | None:
        if not deadline_seconds or deadline_seconds <= 0:
            return None
        remaining = deadline_seconds - (pass_clock() - pass_started_at)
        return max(0.0, remaining) + _LANE_DRAIN_GRACE_SECONDS

    def _harvest_lane(
        future: Future[CommandResult],
        repo: RegisteredRepo,
        repo_lane_start: float,
    ) -> None:
        nonlocal orphan_sweep_calls
        repo_key = repo.key
        try:
            result = future.result()
        except Exception as exc:
            _record_repo_lane_error(repo, exc)
        else:
            per_repo_results[repo_key] = result
            attention_events.extend(_extract_attention_events(repo_key, result))
            if result.data.get("deadline_deferred"):
                deadline_partial_repo_keys.append(repo_key)
            else:
                observed_repo_keys.add(repo_key)

            if not work_only:
                orphan_sweep_calls += 1
        logger.info(
            "fleet pass lane elapsed: lane=%s elapsed_seconds=%.1f",
            repo_key,
            pass_clock() - repo_lane_start,
        )

    def _collect_finished_lanes(timeout: float | None) -> bool:
        done, _not_done = wait(list(outstanding), timeout=timeout, return_when=FIRST_COMPLETED)
        for future in done:
            repo, repo_lane_start = outstanding.pop(future)
            _harvest_lane(future, repo, repo_lane_start)
        return bool(done)

    def _record_lane_overruns() -> None:
        for future, (repo, repo_lane_start) in outstanding.items():
            repo_key = repo.key
            elapsed = pass_clock() - repo_lane_start
            deadline_partial_repo_keys.append(repo_key)
            logger.warning(
                "fleet pass lane overrun: lane=%s elapsed_seconds=%.1f", repo_key, elapsed
            )
            try:
                # write-gate-exempt(issue=2142): no write_gate param; sibling raw calls remain
                log_event(
                    fleet_state_path,
                    "fleet_lane_overrun",
                    {"repo_key": repo_key, "elapsed_seconds": elapsed},
                    repo=repo_key,
                )
            except Exception:
                logger.debug("Failed to record fleet_lane_overrun for %s", repo_key)
        outstanding.clear()

    lane_pool = ThreadPoolExecutor(max_workers=lane_concurrency, thread_name_prefix="fleet-lane")
    try:
        for repo in selected:
            repo_key = repo.key
            if _deadline_exceeded():
                deferred_repo_keys.append(repo_key)
                continue

            waited_for_slot = False
            while len(outstanding) >= lane_concurrency:
                waited_for_slot = True
                if not _collect_finished_lanes(_wait_budget()):
                    break
            if len(outstanding) >= lane_concurrency:
                deferred_repo_keys.append(repo_key)
                continue
            if waited_for_slot and _deadline_exceeded():
                deferred_repo_keys.append(repo_key)
                continue

            repo_lane_start = pass_clock()
            try:
                opened = opener(repo, policy)
            except Exception as exc:
                opened = LaneSkipped(repo, LaneSkip.OPEN_FAILED, error=exc)

            lane_submitted = False
            if isinstance(opened, LaneSkipped) and opened.reason is LaneSkip.STALE:
                stale_repo_root = str(repo.repo_root) if repo.repo_root is not None else ""
                if (
                    opened.unresolved is not None
                    and opened.unresolved.reason is UnresolvedReason.NO_REPO_ROOT
                ):
                    stale_message = f"repo_root not recorded, stale entry skipped: {repo_key}"
                    stale_reason = "repo_root_unrecorded"
                    stale_repo_root = ""
                else:
                    stale_message = f"repo_root missing, stale entry skipped: {stale_repo_root}"
                    stale_reason = "repo_root_missing"
                per_repo_results[repo_key] = CommandResult(
                    True, stale_message, {"stale": True, "pass_skipped": True}
                )
                stale_keys.append(repo_key)
                try:
                    log_event(
                        fleet_state_path,
                        "fleet_registry_stale_entry",
                        {
                            "repo_key": repo_key,
                            "repo_root": stale_repo_root,
                            "reason": stale_reason,
                        },
                        repo=repo_key,
                    )
                except Exception:
                    logger.debug("Failed to record fleet_registry_stale_entry for %s", repo_key)
            else:
                touched_repo_keys.append(repo_key)
                if opened.raw_config is not None:
                    loaded_configs[repo_key] = opened.raw_config
                if opened.retired is not None:
                    retired_by_key[repo_key] = opened.retired

                if isinstance(opened, LaneSkipped):
                    if opened.reason is LaneSkip.RETIRED_QUIESCENT:
                        retired_quiescent_keys.append(repo_key)
                    elif opened.reason is LaneSkip.LOCK_HELD:
                        per_repo_results[repo_key] = CommandResult(
                            True,
                            "supervisor lock held, skipped",
                            {"pass_skipped": True, "reason": "supervisor_lock_held"},
                        )
                        attention_events.append(
                            {
                                "repo_key": repo_key,
                                "type": "skipped",
                                "reason": "supervisor_lock_held",
                            }
                        )
                    elif opened.reason is LaneSkip.OPEN_FAILED:
                        _record_repo_lane_error(
                            repo, opened.error or RuntimeError("lane open failed")
                        )
                elif isinstance(opened, Lane):
                    try:
                        future = lane_pool.submit(
                            _run_fleet_repo_lane,
                            opened,
                            work_only=work_only,
                            limit=limit,
                            merge=merge,
                            ensure_labels=ensure_labels,
                            deadline_exceeded=_deadline_exceeded,
                        )
                    except BaseException as exc:
                        opened.close()
                        if not isinstance(exc, Exception):
                            raise
                        _record_repo_lane_error(repo, exc)
                    else:
                        outstanding[future] = (repo, repo_lane_start)
                        lane_submitted = True

            if not lane_submitted:
                logger.info(
                    "fleet pass lane elapsed: lane=%s elapsed_seconds=%.1f",
                    repo_key,
                    pass_clock() - repo_lane_start,
                )

        budget = _wait_budget()
        drain_deadline = None if budget is None else time.monotonic() + budget
        while outstanding:
            timeout = None if drain_deadline is None else drain_deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                break
            _collect_finished_lanes(timeout)
        _record_lane_overruns()
    finally:
        lane_pool.shutdown(wait=False)

    _selected_order = {repo.key: i for i, repo in enumerate(selected)}
    per_repo_results = dict(
        sorted(per_repo_results.items(), key=lambda kv: _selected_order[kv[0]])
    )

    grace_days = 0
    if global_config is not None:
        grace_days = getattr(
            getattr(global_config, "runtime", None),
            "fleet_registry_stale_grace_days",
            0,
        )
    pruned_keys: list[str] = []
    if stale_keys and grace_days > 0:
        pruned_keys = _prune_stale_registry_entries(fleet_json_path, stale_keys, grace_days, now)
        for pruned_key in pruned_keys:
            try:
                log_event(
                    fleet_state_path,
                    "fleet_registry_stale_entry",
                    {
                        "repo_key": pruned_key,
                        "reason": "pruned_after_grace",
                        "grace_days": grace_days,
                    },
                    repo=pruned_key,
                )
            except Exception:
                logger.debug(
                    "Failed to record fleet_registry_stale_entry prune for %s",
                    pruned_key,
                )

    _touch_registry_last_seen(fleet_json_path, touched_repo_keys, now, retired_by_key)

    if deferred_repo_keys or deferred_autoscale_prologue or deadline_partial_repo_keys:
        try:
            # write-gate-exempt(issue=1832): no write_gate param; sibling raw calls remain
            log_event(
                fleet_state_path,
                "fleet_pass_deadline_deferred",
                {
                    "deadline_seconds": deadline_seconds,
                    "elapsed_seconds": pass_clock() - pass_started_at,
                    "deferred_repo_keys": deferred_repo_keys,
                    "deferred_autoscale_prologue": deferred_autoscale_prologue,
                    "deadline_partial_repo_keys": deadline_partial_repo_keys,
                },
            )
        except Exception:
            logger.debug("Failed to record fleet_pass_deadline_deferred event")

    for repo_key, result in per_repo_results.items():
        try:
            log_event(
                fleet_state_path,
                "fleet_lane_completed",
                {
                    "repo_key": repo_key,
                    "ok": result.ok,
                    "message": result.message,
                    "pass_skipped": bool(result.data.get("pass_skipped")),
                    "errored": bool(result.data.get("errored")),
                },
                repo=repo_key,
            )
        except Exception:
            logger.debug("Failed to record fleet_lane_completed for %s", repo_key)

    digest: dict[str, Any] = {
        "events": attention_events,
        "count": len(attention_events),
        "orphan_sweep_calls": orphan_sweep_calls,
        "emitted": False,
    }
    if notify_config is not None and getattr(notify_config, "enabled", False):
        health_state_file = _fleet_health_state_path(fleet_dir_override)
        live_repo_keys = (
            frozenset(repo.key for repo in registry.repos) | frozenset(registry.malformed_keys)
        ) - frozenset(pruned_keys)
        attention_digest = _build_fleet_attention_digest(
            attention_events,
            state_file=health_state_file,
            observed_repo_keys=frozenset(observed_repo_keys),
            registered_repo_keys=live_repo_keys or None,
        )
        if attention_digest.transitions:
            notify_result = emit_digest(notify_config, attention_digest)
            digest["emitted"] = notify_result.ok
            if notify_result.error:
                digest["notify_error"] = notify_result.error

    ok = all(r.ok for r in per_repo_results.values())
    message = f"fleet pass complete: {len(per_repo_results)} repo(s) processed"
    if not ok:
        failed_count = sum(1 for r in per_repo_results.values() if not r.ok)
        message += f", {failed_count} failed"

    repos_data: dict[str, dict[str, Any]] = {}
    for k, r in per_repo_results.items():
        repo_data = dict(r.data)
        repo_data["ok"] = r.ok
        repo_data["message"] = r.message
        repos_data[k] = repo_data

    api_worker_report = compute_api_worker_fleet_report(
        fleet_dir_override=fleet_dir_override,
        preloaded_configs=loaded_configs,
    )

    return CommandResult(
        ok,
        message,
        {
            "repos": repos_data,
            "digest": digest,
            "stale": stale_keys,
            "pruned": pruned_keys,
            "retired": sorted(key for key, flag in retired_by_key.items() if flag),
            "retired_quiescent": retired_quiescent_keys,
            "deferred": deferred_repo_keys,
            "deferred_autoscale_prologue": deferred_autoscale_prologue,
            "deadline_partial_repo_keys": deadline_partial_repo_keys,
            "api_worker_report": api_worker_report.to_dict()
            if api_worker_report is not None
            else None,
        },
    )


def _is_fleet_pass_active(pass_result: CommandResult) -> bool:
    data = pass_result.data
    if not isinstance(data, dict):
        return False
    digest = data.get("digest") or {}
    if isinstance(digest, dict) and digest.get("count", 0) > 0:
        return True
    for repo_data in data.get("repos", {}).values():
        if not isinstance(repo_data, dict):
            continue
        if repo_data.get("pass_skipped") is True:
            return True
        for section_key in ("dispatch", "dispatch_rework", "dispatch_reviews"):
            section = repo_data.get(section_key) or {}
            if isinstance(section, dict) and section.get("selected_count", 0) > 0:
                return True
        merges = repo_data.get("merges", [])
        if isinstance(merges, list) and any(
            isinstance(m, dict) and m.get("merged") for m in merges
        ):
            return True
        if isinstance(repo_data.get("reviews", []), list) and repo_data.get("reviews"):
            return True
    return False


@dataclass(frozen=True)
class FleetLocalSnapshot:
    repo_snapshots: frozenset[tuple[str, LocalSnapshot]]


def _repo_state_dirs(
    repo_root: Path,
    state_dir: Path,
    config: OrchestratorConfig | None = None,
) -> tuple[Path, Path, Path]:
    default_sessions_dir = layout.sessions_dir_default(state_dir)
    default_worktrees_dir = layout.worktrees_dir(state_dir)
    if config is not None:
        sessions_dir = layout.resolve_state_child(
            config.devin.sessions_dir,
            repo_root=repo_root,
            default=default_sessions_dir,
        )
        worktrees_dir = worktree_roots(config, repo_root, state_dir).active
    else:
        sessions_dir = default_sessions_dir
        worktrees_dir = default_worktrees_dir
    prs_dir = state_dir / "prs"
    return sessions_dir, prs_dir, worktrees_dir


_SNAPSHOT_CONFIG_CACHE: dict[
    tuple[Path, Path | None, str | None],
    tuple[tuple[tuple[int, int, int, int] | None, ...], OrchestratorConfig],
] = {}


def _layer_stat_signature(
    repo_root: Path, explicit: Path | None, fleet_dir_override: str | None
) -> tuple[tuple[int, int, int, int] | None, ...]:
    sig: list[tuple[int, int, int, int] | None] = []
    for _layer, path in config_layer_paths(
        repo_root, explicit, fleet_dir_override=fleet_dir_override
    ):
        try:
            st = path.stat()
            sig.append((st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _snapshot_config(
    repo_root: Path, explicit: Path | None, fleet_dir_override: str | None
) -> OrchestratorConfig:
    key = (repo_root, explicit, fleet_dir_override)
    sig = _layer_stat_signature(repo_root, explicit, fleet_dir_override)
    cached = _SNAPSHOT_CONFIG_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    config = load_layered_config(repo_root, explicit, fleet_dir_override=fleet_dir_override)
    _SNAPSHOT_CONFIG_CACHE[key] = (sig, config)
    return config


def _take_fleet_snapshot(
    *,
    fleet_dir_override: str | None = None,
) -> FleetLocalSnapshot:
    registry = _typed_registry(fleet_dir_override)

    repo_snapshots: set[tuple[str, LocalSnapshot]] = set()
    for repo in registry.repos:
        retired = repo.read_retired()
        state_dir = repo.state_dir
        if state_dir is None or not state_dir.exists():
            continue
        recorded_root = repo.repo_root
        config: OrchestratorConfig | None = None
        if recorded_root is not None and recorded_root.is_dir():
            try:
                config = _snapshot_config(
                    recorded_root,
                    repo.config_path,
                    fleet_dir_override,
                )
            except Exception:  # noqa: BLE001 - match count_fleet_live_sessions containment
                config = None
        repo_root = recorded_root if recorded_root is not None else Path()
        if retired and retired_repo_is_quiescent(repo_root, config, state_dir):
            continue
        sessions_dir, prs_dir, worktrees_dir = _repo_state_dirs(repo_root, state_dir, config)
        repo_snapshots.add((repo.key, take_snapshot(sessions_dir, prs_dir, worktrees_dir)))

    return FleetLocalSnapshot(frozenset(repo_snapshots))


def _has_fleet_delta(
    before: FleetLocalSnapshot,
    after: FleetLocalSnapshot,
) -> bool:
    return before.repo_snapshots != after.repo_snapshots


def _fleet_has_configured_repos(
    fleet_dir_override: str | None, repos: tuple[str, ...] | None
) -> bool:
    return any(
        not repo.read_retired() for repo in _typed_registry(fleet_dir_override).select(repos)
    )


RESTART_EXIT_REASONS = frozenset({"self_deploy", "head_drift", BOOT_SYNC_EXIT_REASON})

FLEET_PAUSED_EXIT_REASON = "fleet_paused"

_PASS_SUMMARY_REASON_MAX_CHARS = 500


_FLEET_WATCHDOG_TASK_NAME = "charlie-fleet-pass"

_SUPERVISOR_RESTART_WATCHDOG_DISABLED = "supervisor_restart_watchdog_disabled"


@dataclass(frozen=True)
class WatchdogProbe:
    armed: bool | None
    detail: str


def probe_fleet_watchdog(
    *,
    task_name: str = _FLEET_WATCHDOG_TASK_NAME,
    run_command: Callable[..., RunResult] = run_captured,
    timeout_seconds: int = 15,
) -> WatchdogProbe:
    if sys.platform == "darwin":
        armed, detail = launchd_probe.probe_launchd_job(
            run_command=run_command, timeout_seconds=timeout_seconds
        )
        return WatchdogProbe(armed, detail)
    if sys.platform != "win32":
        return WatchdogProbe(
            None, f"not probed (schtasks is Windows-only; platform={sys.platform})"
        )
    res = run_command(
        ["schtasks", "/query", "/tn", task_name, "/fo", "LIST", "/v"],
        cwd=orchestrator_root(),
        timeout_seconds=timeout_seconds,
    )
    if not res.ok:
        detail = (res.stderr or res.error or "").strip()
        return WatchdogProbe(
            None,
            f"schtasks query for {task_name!r} failed: {detail}"
            if detail
            else f"schtasks query for {task_name!r} failed",
        )
    for line in (res.stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Scheduled Task State:"):
            state = stripped.split(":", 1)[1].strip()
            if state.lower() == "enabled":
                return WatchdogProbe(True, f"task {task_name!r} is Enabled")
            if state.lower() == "disabled":
                return WatchdogProbe(False, f"task {task_name!r} is Disabled")
            return WatchdogProbe(
                None, f"task {task_name!r} Scheduled Task State={state!r} (unrecognized)"
            )
    return WatchdogProbe(None, f"could not parse 'Scheduled Task State' for {task_name!r}")


def _alert_watchdog_not_armed(
    probe: WatchdogProbe,
    *,
    exit_reason: str,
    notify_config: Any,
    notify_enabled: bool,
    fleet_dir_override: str | None,
    now_str: str,
) -> None:
    print(
        f"[{now_str}] watchdog not armed: {probe.detail}; "
        f"restart exit (reason={exit_reason}) will not be relaunching the "
        f"fleet -- the scheduled task is disabled, so this clean exit turns "
        f"into a silent outage unless the task is re-enabled",
        flush=True,
    )
    try:
        log_event(
            supervisor_heartbeat_path(fleet_dir_override),
            _SUPERVISOR_RESTART_WATCHDOG_DISABLED,
            {
                "exit_reason": exit_reason,
                "task": _FLEET_WATCHDOG_TASK_NAME,
                "detail": probe.detail,
            },
            repo="fleet",
        )
    except OSError as exc:  # pragma: no cover - defensive
        logger.warning("Failed to log watchdog-not-armed event: %s", exc)

    if notify_config is not None and notify_enabled:
        _emit_fleet_transition(
            notify_config,
            AttentionEntry(
                issue_number=-1,
                adapter_kind="fleet-watchdog",
                health="ERROR",
                previous_health=None,
                last_log_line=(
                    f"fleet watchdog scheduled task "
                    f"{_FLEET_WATCHDOG_TASK_NAME!r} is disabled; supervisor "
                    f"exited for restart (reason={exit_reason}) but nothing "
                    f"will relaunch it -- re-enable the task to restore the fleet"
                ),
                pid=os.getpid(),
            ),
            fleet_dir_override,
            persistent=False,
        )


def _record_ci_fleet_provenance(state_path: Path) -> None:
    snapshot = ci_fleet_provenance_snapshot()
    log_event(
        state_path,
        "ci_fleet_provenance",
        ci_fleet_provenance_payload(snapshot),
        repo="fleet",
    )


def run_fleet_supervise(
    *,
    fleet_dir_override: str | None = None,
    repos: tuple[str, ...] | None = None,
    limit: int | None = None,
    merge: bool | None = None,
    dry_run: bool = False,
    poll_interval_override: int | None = None,
    max_runtime_override: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_passes: int | None = None,
) -> CommandResult:
    anchor = verify_interpreter_anchored_editables()
    if not anchor.ok:
        logger.error("VENV EDITABLE ANCHOR VIOLATION: %s", anchor.detail)
        log_event(
            supervisor_runtime_paths(layout.DEFAULT_STATE_DIR).state_file,
            "venv_editable_anchor_violation",
            {"detail": anchor.detail},
        )
        return CommandResult(False, f"refusing to supervise: {anchor.detail}", {})
    logger.info("Venv editable anchor: %s", anchor.detail)

    lock_path = layout.fleet_supervisor_lock_path(override=fleet_dir_override)
    lock = try_acquire_supervisor_lock(lock_path)
    if lock is None:
        return CommandResult(
            False,
            "fleet supervisor already running (fleet-supervisor.lock held)",
            {"exit_reason": "lock_held", "restart_requested": False},
        )

    try:
        if not dry_run:
            boot_repair = heal_pending_sync_at_boot(
                orchestrator_root(),
                state_root=supervisor_runtime_paths(
                    peek_runtime_state_dir(Path.cwd(), fleet_dir_override=fleet_dir_override)
                ).root,
                live_count=lambda: count_fleet_live_sessions(fleet_dir_override)[0],
            )
            if boot_repair.detail is not None:
                logger.warning("Boot pending-sync repair: %s", boot_repair.detail)
            if boot_repair.synced:
                logger.info("Boot pending-sync repair: synced via %s", boot_repair.detected_via)
                return boot_sync_restart_result(
                    boot_repair,
                    lock=lock,
                    fleet_dir_override=fleet_dir_override,
                    restart_exit_reasons=RESTART_EXIT_REASONS,
                    probe_watchdog=probe_fleet_watchdog,
                    alert_watchdog_not_armed=_alert_watchdog_not_armed,
                )

        def _report_global_load_failure(exc: Exception) -> None:
            logger.warning(
                "Fleet supervisor could not load the global config layer; "
                "continuing with per-repo config only (fleet-wide knobs fall back "
                "to per-repo values or defaults): %s",
                exc,
            )
            print(f"config load failed, continuing on per-repo config: {exc}", flush=True)

        global_config = load_fleet_global_config(
            load_layered_config,
            Path.cwd(),
            fleet_dir_override=fleet_dir_override,
            fallback=OrchestratorConfig(),
            report=_report_global_load_failure,
        )

        global_config_path = layout.global_config_path(override=fleet_dir_override)
        logger.info(
            "Fleet supervisor global config: path=%s %s",
            global_config_path,
            describe_config_file(global_config_path),
        )

        notify_config = _fleet_notify_config(global_config)

        report_notify_resolution(
            notify_config,
            global_config_path,
            layout.state_file_path(fleet_dir(override=fleet_dir_override)),
        )

        overrides: dict[str, int] = {}
        if poll_interval_override is not None:
            overrides["poll_interval_seconds"] = poll_interval_override
        if max_runtime_override is not None:
            overrides["max_runtime_minutes"] = max_runtime_override
        cfg = replace(global_config.supervisor, **overrides)
        fleet_cfg = getattr(global_config, "fleet_supervisor", None)
        if fleet_cfg is None:
            fleet_cfg = FleetSupervisorConfig()
        foreman_pass_enabled, foreman_pass_interval = _foreman_pass_cadence(
            global_config, dry_run=dry_run
        )
        state_root = supervisor_runtime_paths(global_config.runtime.state_dir).root

        startup_preflight = run_preflight(
            PreflightPaths(repo_root=orchestrator_root(), state_dir=state_root),
            global_config.runtime.preflight,
        )
        if not startup_preflight.ok:
            fatal_check = startup_preflight.fatal_failures[0]
            detail = f"{fatal_check.name}: {fatal_check.detail}"
            print(f"PREFLIGHT REFUSAL (supervisor startup): {detail}", file=sys.stderr, flush=True)
            logger.error("Fleet supervisor refused to start: %s", detail)
            lock.release()
            return CommandResult(
                False,
                f"fleet supervisor refused to start: preflight failed ({detail})",
                {
                    "exit_code": PREFLIGHT_REFUSAL_EXIT_CODE,
                    "preflight_refused": True,
                    "check": fatal_check.name,
                    "detail": fatal_check.detail,
                },
            )

        pass_number = 0
        total_repo_passes = 0
        total_attention_events = 0
        total_failed_repos = 0
        labels_ensure_pending = True
        total_errored_repos = 0
        total_conditions_repos = 0
        start_time = clock()
        exit_reason: str | None = None
        drain_state = FleetStopState()
        full_pass_interval = cfg.full_pass_interval_seconds
        last_full_pass_at = start_time - full_pass_interval
        foreman_child: Any | None = None
        last_foreman_pass_at = start_time - foreman_pass_interval
        snapshot = _take_fleet_snapshot(fleet_dir_override=fleet_dir_override)

        prior = detect_prior_abnormal_exit(fleet_dir_override)
        if prior is not None:
            record_prior_abnormal_exit(fleet_dir_override, prior)
            print(
                f"[{datetime.datetime.now().strftime('%H:%M:%S')}] supervisor: prior "
                f"supervisor terminated without an exit event (last beat "
                f"{prior.get('prior_last_beat_at')}); recorded retroactive "
                f"supervisor_exited",
                flush=True,
            )
            if notify_config is not None and getattr(notify_config, "enabled", False):
                _emit_fleet_transition(
                    notify_config,
                    AttentionEntry(
                        issue_number=-1,
                        adapter_kind="fleet-supervisor",
                        health="ERROR",
                        previous_health=None,
                        last_log_line=(
                            f"prior supervisor terminated without an exit event "
                            f"(last beat {prior.get('prior_last_beat_at')})"
                        ),
                        pid=prior.get("prior_pid"),
                    ),
                    fleet_dir_override,
                    persistent=False,
                )

        wedge_loop = detect_wedge_kill_loop(
            fleet_dir_override, threshold=fleet_cfg.wedge_kill_loop_alarm
        )
        if wedge_loop is not None:
            record_wedge_kill_loop(fleet_dir_override, wedge_loop)
            print(
                f"[{datetime.datetime.now().strftime('%H:%M:%S')}] supervisor: "
                f"{wedge_loop['count']} consecutive wedge-kills with no completed "
                f"pass in between (threshold={wedge_loop['threshold']}); recorded "
                f"supervisor_wedge_loop",
                flush=True,
            )
            if notify_config is not None and getattr(notify_config, "enabled", False):
                _emit_fleet_transition(
                    notify_config,
                    AttentionEntry(
                        issue_number=-1,
                        adapter_kind="fleet-supervisor",
                        health="ERROR",
                        previous_health=None,
                        last_log_line=(
                            f"{wedge_loop['count']} consecutive wedge-kills with no "
                            f"completed pass in between "
                            f"(threshold={wedge_loop['threshold']})"
                        ),
                        pid=None,
                    ),
                    fleet_dir_override,
                    persistent=False,
                )

        started_at_iso = utc_now()
        record_supervisor_started(
            fleet_dir_override,
            pid=os.getpid(),
            started_at=started_at_iso,
            full_pass_interval_seconds=full_pass_interval,
            max_pass_runtime_seconds=fleet_cfg.max_pass_runtime_seconds,
            wedge_kill_loop_alarm=fleet_cfg.wedge_kill_loop_alarm,
            orchestrator_root=str(orchestrator_root()),
        )

        _record_ci_fleet_provenance(supervisor_heartbeat_path(fleet_dir_override))

        _exit_code = 0
        _exit_reason = "completed"

        startup_head = read_head_sha(orchestrator_root())

        reap_scheduler: tuple[threading.Thread, threading.Event] | None = None
    except BaseException:
        lock.release()
        raise

    try:
        if fleet_cfg.reap_sweep_interval_seconds > 0:
            reap_scheduler = _start_fleet_reap_scheduler(
                interval_seconds=fleet_cfg.reap_sweep_interval_seconds,
                fleet_dir_override=fleet_dir_override,
                repos=repos,
                dry_run=dry_run,
            )
        while True:
            now = clock()
            update_supervisor_heartbeat(
                fleet_dir_override,
                pass_number=pass_number,
                last_beat_at=utc_now(),
                orchestrator_root=str(orchestrator_root()),
            )
            if cfg.max_runtime_minutes is not None and cfg.max_runtime_minutes > 0:
                elapsed_minutes = (now - start_time) / 60.0
                if elapsed_minutes >= cfg.max_runtime_minutes:
                    exit_reason = "max_runtime"
                    _exit_reason = "max_runtime"
                    break
            if max_passes is not None and pass_number >= max_passes:
                exit_reason = "max_passes"
                _exit_reason = "max_passes"
                break

            stop_reason = drain_state.poll_stop_marker(fleet_dir_override)
            if stop_reason is not None:
                exit_reason = _exit_reason = stop_reason
                break

            if fleet_pause_pending(fleet_dir_override):
                print(
                    f"[{datetime.datetime.now().strftime('%H:%M:%S')}] fleet paused "
                    f"({layout.FLEET_PAUSE_FILENAME} present); exiting (live workers untouched)",
                    flush=True,
                )
                exit_reason = _exit_reason = FLEET_PAUSED_EXIT_REASON
                _exit_code = EXIT_FLEET_PAUSED
                break

            foreman_child, last_foreman_pass_at = _maybe_start_foreman_pass(
                foreman_child,
                last_foreman_pass_at,
                now=now,
                interval_seconds=foreman_pass_interval,
                enabled=foreman_pass_enabled,
                fleet_dir_override=fleet_dir_override,
            )

            new_snapshot = _take_fleet_snapshot(fleet_dir_override=fleet_dir_override)
            fallback_due = (now - last_full_pass_at) >= full_pass_interval
            run_pass = _has_fleet_delta(snapshot, new_snapshot) or fallback_due

            if drain_state.drain_tick(fleet_dir_override, new_snapshot, pass_due=run_pass):
                exit_reason = _exit_reason = "operator_stop_drained"
                break

            if not run_pass:
                snapshot = new_snapshot
                sleep(float(cfg.poll_interval_seconds))
                continue

            now_str = datetime.datetime.now().strftime("%H:%M:%S")

            pass_number += 1
            last_full_pass_at = now

            deploy = (
                self_deploy(
                    orchestrator_root(),
                    state_root=state_root,
                    fleet_dir_override=fleet_dir_override,
                    dry_run=dry_run,
                    failure_alarm_threshold=fleet_cfg.self_deploy_failure_alarm,
                    pull_ci_fleet=fleet_cfg.self_deploy_pull_ci_fleet,
                    starvation_seconds=fleet_cfg.dependency_sync_starvation_seconds,
                )
                if not drain_state.draining
                else None
            )
            notify_enabled = notify_config is not None and getattr(notify_config, "enabled", False)
            if deploy is not None and not deploy.ok:
                print(
                    f"[{now_str}] self-deploy skipped: {deploy.error}",
                    flush=True,
                )
                if deploy.alertable and notify_enabled:
                    entry = AttentionEntry(
                        issue_number=-1,
                        adapter_kind="self-deploy",
                        health="ERROR",
                        previous_health=None,
                        last_log_line=deploy.error,
                        pid=None,
                    )
                    _emit_fleet_transition(notify_config, entry, fleet_dir_override)
            elif deploy is not None and deploy.previewed:
                print(f"[{now_str}] self-deploy: {deploy.message}", flush=True)
            elif deploy is not None:
                if deploy.synced or deploy.venv_repaired:
                    print(f"[{now_str}] self-deploy: {deploy.message}", flush=True)
                if deploy.starved:
                    print(
                        f"[{now_str}] self-deploy: {deploy.message}; starvation "
                        "bound reached -- suppressing new dispatch until the "
                        "fleet is idle",
                        flush=True,
                    )
                if notify_enabled:
                    entry = AttentionEntry(
                        issue_number=-1,
                        adapter_kind="self-deploy",
                        health="REPAIRED" if deploy.venv_repaired else "OK",
                        previous_health=None,
                        last_log_line=deploy.message,
                        pid=None,
                    )
                    _emit_fleet_transition(notify_config, entry, fleet_dir_override)

            from_sha = deploy.from_sha if deploy is not None else None
            to_sha = deploy.to_sha if deploy is not None else None
            if (
                deploy is not None
                and deploy.ok
                and deploy.pulled
                and from_sha
                and to_sha
                and (deploy.head_changed or deploy.synced)
            ):
                if deploy.head_changed:
                    print(
                        f"[{now_str}] self-deploy: HEAD moved {from_sha[:12]} -> "
                        f"{to_sha[:12]}; exiting for watchdog restart to pick up new code",
                        flush=True,
                    )
                    _exit_reason = "self_deploy_head_moved"
                else:
                    print(
                        f"[{now_str}] self-deploy: deferred dependency sync landed "
                        f"({from_sha[:12]} -> {to_sha[:12]}); exiting for watchdog "
                        "restart to load the new dependencies",
                        flush=True,
                    )
                    _exit_reason = "self_deploy_synced"
                exit_reason = "self_deploy"
                watchdog = probe_fleet_watchdog()
                if watchdog.armed is False:
                    _alert_watchdog_not_armed(
                        watchdog,
                        exit_reason=exit_reason,
                        notify_config=notify_config,
                        notify_enabled=notify_enabled,
                        fleet_dir_override=fleet_dir_override,
                        now_str=now_str,
                    )
                break

            current_head = (
                startup_head if drain_state.draining else read_head_sha(orchestrator_root())
            )
            if startup_head and current_head and current_head != startup_head:
                print(
                    f"[{now_str}] HEAD drift detected: startup={startup_head[:12]} "
                    f"current={current_head[:12]} (moved externally); exiting for "
                    f"watchdog restart to pick up new code",
                    flush=True,
                )
                exit_reason = "head_drift"
                _exit_reason = "head_drift_restart"
                watchdog = probe_fleet_watchdog()
                if watchdog.armed is False:
                    _alert_watchdog_not_armed(
                        watchdog,
                        exit_reason=exit_reason,
                        notify_config=notify_config,
                        notify_enabled=notify_enabled,
                        fleet_dir_override=fleet_dir_override,
                        now_str=now_str,
                    )
                break

            if not drain_state.draining:
                synced = run_main_sync_pass(
                    fleet_dir_override=fleet_dir_override,
                    exclude_root=orchestrator_root(),
                    dry_run=dry_run,
                )
                for line in format_pass_lines(synced):
                    print(f"[{now_str}] main-sync: {line}", flush=True)
                for entry in health_entries(synced) if notify_enabled else ():
                    _emit_fleet_transition(notify_config, entry, fleet_dir_override)

            pass_result = fleet_loop(
                fleet_dir_override=fleet_dir_override,
                global_config=global_config,
                repos=repos,
                limit=limit,
                merge=merge,
                dry_run=dry_run,
                work_only=False,
                ensure_labels=labels_ensure_pending,
                drain=drain_state.draining or (deploy is not None and deploy.starved),
                deadline_seconds=fleet_cfg.max_pass_runtime_seconds,
                pass_clock=clock,
            )
            labels_ensure_pending = False
            record_fleet_pass_completed(
                fleet_dir_override,
                pass_number=pass_number,
                outcome="ok" if pass_result.ok else "failed",
            )

            data = pass_result.data
            repos_data = data.get("repos", {}) if isinstance(data, dict) else {}
            digest = data.get("digest", {}) if isinstance(data, dict) else {}
            repo_count = len(repos_data)
            errored = sum(
                1
                for r in repos_data.values()
                if isinstance(r, dict) and not r.get("ok", True) and r.get("errored")
            )
            conditions = sum(
                1
                for r in repos_data.values()
                if isinstance(r, dict) and not r.get("ok", True) and not r.get("errored")
            )
            failed = errored + conditions
            attention_count = digest.get("count", 0) if isinstance(digest, dict) else 0

            total_repo_passes += repo_count
            total_attention_events += attention_count
            total_failed_repos += failed
            total_errored_repos += errored
            total_conditions_repos += conditions

            for repo_key, r in repos_data.items():
                if isinstance(r, dict) and not r.get("ok", True):
                    reason = str(r.get("message") or "").strip()
                    if reason:
                        logger.warning(
                            "fleet pass %s: %s not ok: %s", pass_number, repo_key, reason
                        )

            summary = (
                f"[{now_str}] fleet pass {pass_number}: {repo_count} repo(s), "
                f"{repo_count - failed} ok, {errored} errored, "
                f"{conditions} with conditions, "
                f"{attention_count} attention event(s)"
            )
            if failed:
                raw_reasons = (
                    str(r.get("message") or "").strip()
                    for r in repos_data.values()
                    if isinstance(r, dict) and not r.get("ok", True)
                )
                reasons = sorted({m for m in raw_reasons if m})
                if reasons:
                    reason_text = "; ".join(reasons)
                    if len(reason_text) > _PASS_SUMMARY_REASON_MAX_CHARS:
                        reason_text = reason_text[: _PASS_SUMMARY_REASON_MAX_CHARS - 3] + "..."
                    summary += f" [{reason_text}]"

            print(summary, flush=True)

            api_worker_report = data.get("api_worker_report") if isinstance(data, dict) else None
            if isinstance(api_worker_report, dict) and api_worker_report.get("line"):
                print(f"[{now_str}] {api_worker_report['line']}", flush=True)

            snapshot = _take_fleet_snapshot(fleet_dir_override=fleet_dir_override)

            if drain_state.drain_complete_if_empty(fleet_dir_override, snapshot):
                exit_reason = _exit_reason = "operator_stop_drained"
                break

            sleep(
                float(
                    cfg.active_cooldown_seconds
                    if _is_fleet_pass_active(pass_result)
                    else cfg.poll_interval_seconds
                )
            )

        try:
            record_zero_pass_streak(
                orchestrator_root(),
                repo_passes=total_repo_passes,
                repos_configured=_fleet_has_configured_repos(fleet_dir_override, repos),
                threshold=fleet_cfg.zero_pass_alarm,
            )
        except Exception as streak_exc:  # noqa: BLE001 - bookkeeping must not alter exit semantics
            logger.warning(
                "zero-pass streak bookkeeping failed (exit_reason=%s): %s",
                exit_reason or "unknown",
                streak_exc,
            )
    except KeyboardInterrupt:
        _exit_reason = "keyboard_interrupt"
        exit_reason = "interrupted"
    except Exception as exc:
        _exit_code = 1
        _exit_reason = "exception"
        elapsed_s = clock() - start_time
        reason = exit_reason or "aborted"
        return CommandResult(
            False,
            f"fleet supervisor aborted on pass {pass_number}: {exc}",
            {
                "exit_reason": reason,
                "restart_requested": reason in RESTART_EXIT_REASONS,
                "passes": pass_number,
                "total_repo_passes": total_repo_passes,
                "total_attention_events": total_attention_events,
                "total_failed_repos": total_failed_repos,
                "total_errored_repos": total_errored_repos,
                "total_conditions_repos": total_conditions_repos,
                "elapsed_seconds": elapsed_s,
            },
        )
    finally:
        if reap_scheduler is not None:
            reap_thread, reap_stop_event = reap_scheduler
            reap_stop_event.set()
            reap_thread.join(timeout=10)
        lock.release()
        try:
            record_supervisor_exit(
                fleet_dir_override,
                exit_code=_exit_code,
                passes=pass_number,
                started_at=started_at_iso,
                reason=_exit_reason,
            )
            if (
                is_exit_alertable(_exit_code)
                and notify_config is not None
                and getattr(notify_config, "enabled", False)
            ):
                _emit_fleet_transition(
                    notify_config,
                    AttentionEntry(
                        issue_number=-1,
                        adapter_kind="fleet-supervisor",
                        health="ERROR",
                        previous_health=None,
                        last_log_line=(
                            f"supervisor exited abnormally (exit_code={_exit_code}, "
                            f"reason={_exit_reason}, passes={pass_number})"
                        ),
                        pid=os.getpid(),
                    ),
                    fleet_dir_override,
                    persistent=False,
                )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("supervisor exit instrumentation failed: %s", exc)

    elapsed_s = clock() - start_time
    elapsed_str = str(datetime.timedelta(seconds=int(elapsed_s)))
    return CommandResult(
        True,
        f"fleet supervisor complete: {pass_number} pass(es) in {elapsed_str}, "
        f"{total_repo_passes} repo pass(es), {total_attention_events} attention "
        f"event(s), {total_errored_repos} errored, "
        f"{total_conditions_repos} with conditions "
        f"[exit_reason={exit_reason or 'unknown'}]",
        {
            "passes": pass_number,
            "total_repo_passes": total_repo_passes,
            "total_attention_events": total_attention_events,
            "total_failed_repos": total_failed_repos,
            "total_errored_repos": total_errored_repos,
            "total_conditions_repos": total_conditions_repos,
            "elapsed_seconds": elapsed_s,
            "exit_reason": exit_reason or "unknown",
            "restart_requested": exit_reason in RESTART_EXIT_REASONS,
            "fleet_paused": exit_reason == FLEET_PAUSED_EXIT_REASON,
        },
    )


def _record_supervise_loop_cap_event(result: SuperviseLoopResult) -> None:
    try:
        state_path = layout.state_file_path(layout.default_state_root(orchestrator_root()))
        log_event(
            state_path,
            "supervise_relaunch_cap_reached",
            {
                "launches": result.launches,
                "relaunches": result.relaunches,
                "last_exit_code": result.last_exit_code,
                "cap_cause": result.cap_cause,
            },
        )
    except Exception:
        logger.exception("Failed to record supervise relaunch cap event")


def _spawn_supervise_child(
    supervise_args: Sequence[str],
    *,
    wedge_watchdog_factory: Callable[[subprocess.Popen[Any]], WedgeWatchdog | None] | None = None,
) -> int:
    command = [sys.executable, "-m", "charlie_work", "fleet", "supervise", *supervise_args]
    process = subprocess.Popen(
        command,
        cwd=str(orchestrator_root()),
        **no_console_window_kwargs(),
    )
    watchdog = None
    watchdog_thread = None
    if wedge_watchdog_factory is not None:
        watchdog = wedge_watchdog_factory(process)
        if watchdog is not None:
            watchdog_thread = watchdog.start()
    exit_code = process.wait()
    if watchdog is not None and watchdog_thread is not None and watchdog.killed:
        watchdog_thread.join(timeout=10.0)
    return exit_code


def _default_wedge_watchdog(process: subprocess.Popen[Any]) -> WedgeWatchdog:
    return WedgeWatchdog(process, supervisor_heartbeat_path(None))


_USE_DEFAULT_WATCHDOG: Any = object()


def run_fleet_supervise_loop(
    *,
    supervise_args: Sequence[str] = (),
    max_relaunches: int = DEFAULT_MAX_RELAUNCHES,
    spawn: Callable[[int], int] | None = None,
    on_cap_reached: Callable[[SuperviseLoopResult], None] | None = None,
    wedge_watchdog_factory: Callable[[subprocess.Popen[Any]], WedgeWatchdog | None]
    | object = _USE_DEFAULT_WATCHDOG,
    fleet_dir_override: str | None = None,
) -> CommandResult:
    args = tuple(supervise_args)
    watchdog_factory: Callable[[subprocess.Popen[Any]], WedgeWatchdog | None] | None
    if wedge_watchdog_factory is _USE_DEFAULT_WATCHDOG:
        watchdog_factory = _default_wedge_watchdog
    else:
        watchdog_factory = wedge_watchdog_factory  # type: ignore[assignment]

    def _default_spawn(_launch_number: int) -> int:
        return _spawn_supervise_child(args, wedge_watchdog_factory=watchdog_factory)

    try:
        result = run_supervise_relaunch_loop(
            spawn if spawn is not None else _default_spawn,
            max_relaunches=max_relaunches,
            log=lambda message: print(message, flush=True),
            on_cap_reached=(
                on_cap_reached if on_cap_reached is not None else _record_supervise_loop_cap_event
            ),
            stop_requested=lambda: (
                fleet_stop_pending(fleet_dir_override) or fleet_pause_pending(fleet_dir_override)
            ),
        )
    except KeyboardInterrupt:
        return supervise_loop_interrupted_result()

    ok = result.last_exit_code in (0, EXIT_RESTART_REQUESTED, EXIT_FLEET_PAUSED)
    return CommandResult(
        ok,
        f"supervise-loop: {result.launches} launch(es), {result.relaunches} relaunch(es), "
        f"last exit {result.last_exit_code}"
        + (" (relaunch cap reached)" if result.cap_reached else ""),
        {
            "launches": result.launches,
            "relaunches": result.relaunches,
            "last_exit_code": result.last_exit_code,
            "cap_reached": result.cap_reached,
            "cap_cause": result.cap_cause,
            "stop_requested": result.stop_requested,
        },
    )
