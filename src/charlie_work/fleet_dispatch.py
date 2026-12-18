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

# Re-exported so the extraction (issue #1755 round-2 review) keeps the
# ``fleet_dispatch.<name>`` facade intact for existing callers/tests; the
# implementations live in the fleet_health_baseline domain module.
from .fleet_health_baseline import _load_fleet_health_state, _save_fleet_health_state  # noqa: F401
from .fleet_health_baseline import reconcile_fleet_health_baselines  # noqa: F401
from .fleet_paths import fleet_dir, warn_fleet_dir_virtualization_on_write
from .fleet_registry import (
    FleetRegistry,
    RegisteredRepo,
    Unresolved,
    _load_registry,
    _select_repos,
    count_fleet_live_sessions,
    count_fleet_runners,
)
from .fleet_registry_touch import _touch_registry_last_seen
from .fleet_lanes import Lane, LanePolicy

# Re-exported so the issue #1934 extraction keeps the
# ``fleet_dispatch.<name>`` facade intact for existing callers/tests; the
# implementations live in the fleet_lanes domain module.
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
    apply_fleet_drain_config,
    fleet_stop_pending,
    supervise_loop_interrupted_result,
)

# Re-exported so the issue #3122 ratchet extraction keeps the
# ``fleet_dispatch.<name>`` facade intact for existing callers/tests; the
# implementations live in the foreman_pass_spawn domain module.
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
from .local_issues import github_client_for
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
from .repo_retirement import entry_config_path, retired_pass_disposition, retired_repo_is_quiescent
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

from .state import save_state, state_lock, utc_now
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
from .workflow import DEFERRED_BY_CONCURRENCY_REASON_PREFIX, OrchestratorApp

logger = logging.getLogger(__name__)

# Event kind for the guard that refuses to actuate runners when the editable
# ci_fleet dependency has uncommitted changes in its working tree (issue #927).
_CI_FLEET_WORKTREE_DIRTY_KIND = "ci_fleet_worktree_dirty"
_CI_FLEET_STATUS_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class _CiFleetDirtyCheck:
    """Outcome of checking whether the editable ci_fleet source tree is dirty.

    ``is_dirty`` is only True when a real git working tree was found and
    ``git status --porcelain src/`` returned non-empty output. Every other
    outcome (no origin, no .git, git error, clean tree) returns False so the
    guard fails inert, never closed.
    """

    is_dirty: bool
    repo_root: Path | None = None
    dirty_paths: tuple[str, ...] = ()
    reason: str | None = None


def _ci_fleet_module_path() -> Path | None:
    """Resolve the filesystem path of the imported ``ci_fleet`` module.

    Returns None when ``ci_fleet`` is not importable or is a namespace package
    with no ``__init__.py`` origin. Whether that path is an editable source
    tree or a wheel install under ``site-packages`` is a separate question --
    answered by :func:`_is_under_site_packages` at the decision point in
    :func:`_ci_fleet_worktree_dirty`, not here.
    """
    spec = importlib.util.find_spec("ci_fleet")
    if spec is None or not spec.origin:
        return None
    return Path(spec.origin).resolve()


#: Directory names that hold installed (non-editable) packages. An editable
#: install's ``__file__`` points at the source tree, never inside one of these;
#: a wheel install's ``__file__`` always does. This is the structural signal
#: that distinguishes them without reading install metadata (``direct_url.json``
#: etc.) that is written by the same install command as the package itself and
#: therefore cannot cross-check the install's own claim.
_SITE_PACKAGE_DIRS = frozenset({"site-packages", "dist-packages"})


def _is_under_site_packages(path: Path) -> bool:
    """Return True when ``path`` is inside a ``site-packages``/``dist-packages`` directory.

    A wheel install lives under one of these; an editable install's resolved
    ``__file__`` points at the source tree outside them. This is what lets the
    dirty-worktree guard tell a real editable ci_fleet checkout from a wheel
    install that happens to be nested inside a dev worktree's own ``.venv``
    (issue #1511): the walk-up from the wheel would find the *worktree's* ``.git``
    and treat the entire active checkout as "the ci_fleet dependency tree".
    """
    return any(parent.name in _SITE_PACKAGE_DIRS for parent in path.parents)


def _ci_fleet_worktree_dirty(module_file: Path | None = None) -> _CiFleetDirtyCheck:
    """Check the editable ci_fleet source tree for uncommitted src/ changes.

    Walks up from ``ci_fleet.__file__`` (or the supplied ``module_file``) to
    the nearest ``.git`` and runs ``git status --porcelain -- src/``. Returns
    ``is_dirty=True`` when that output is non-empty, with the dirty paths.
    Returns ``is_dirty=False`` for a clean tree or whenever the check cannot
    safely run, so the guard never blocks allocation because the guard itself
    broke.
    """
    if module_file is None:
        module_file = _ci_fleet_module_path()
    if module_file is None:
        return _CiFleetDirtyCheck(
            is_dirty=False,
            reason="ci_fleet has no resolvable module origin",
        )

    # Issue #1511: a wheel install under site-packages -- including one nested
    # inside a dev worktree's own ``.venv`` -- is not an editable source tree.
    # The walk-up below would find the worktree's ``.git`` and treat the entire
    # active checkout as "the ci_fleet dependency tree", flagging it dirty for
    # any uncommitted ``src/`` file regardless of whether it touches ci_fleet.
    # Short-circuit to inert per the existing docstring contract: the guard is
    # only meaningful for an editable install whose working tree IS ci_fleet's.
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
    """Run ci_fleet's ``run_allocation_pass`` with the #927 actuation guard applied.

    ``gh`` is the read-only Edge client (``GitHub.ci_fleet_client()``), which
    this wrapper only forwards to ci_fleet.

    This is the single point of enforcement for the dirty-worktree guard:
    every caller that can start or park a runner listener must go through
    this wrapper rather than calling ``run_allocation_pass`` directly, so a
    future caller inherits the guard by construction instead of needing its
    own copy of the dirty-check. It currently has two callers -- the
    unattended supervisor prologue (``_run_fleet_allocation_prologue``) and
    the operator-driven ``charlie runners allocate`` command
    (``runners_provision_allocate_command.run_runners_allocate``) -- and both
    must see identical behavior, since either one actuating while dirty
    defeats the issue's purpose.

    Issue #927: the editable ci_fleet dependency is a foreign working tree.
    If its src/ directory has uncommitted changes, this forces the pass to
    run in dry-run mode so it plans and reports but never parks or starts a
    runner. The guard is deliberately inert on any failure (wheel install, no
    .git, git error) so an unrelated git problem cannot stop allocation.

    Returns the pass result together with the dirty-check outcome so callers
    can render their own event/log formatting around the decision.
    """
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
    """Fleet-wide api-worker observability line (issue #483).

    Read-only snapshot rendered in the fleet status / pass summary. The
    ``provider``, ``today_usd``, ``lifetime_usd``, and ``cap_usd`` fields come
    from a representative repo (the first enabled repo, or the first configured
    repo when none are enabled). ``live`` is the fleet-wide count of alive
    ``adapter_kind == "api"`` workers. ``enabled_k``/``enabled_m`` is the
    fleet-wide enablement ratio across all repos that configure the section.
    """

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
    """Return True when the api_worker section is non-default (configured).

    A bare ``api_worker: {enabled: false}`` with no providers/budget is the
    package default and carries nothing to report. A section with providers
    set but ``enabled: false`` is the built-but-dormant case.
    """
    return config.api_worker != ApiWorkerConfig()


def _typed_registry(fleet_dir_override: str | None) -> FleetRegistry:
    """The Fleet registry for the config-only walkers. Transitional: read through
    this module's ``_load_registry`` name so tests that patch it keep intercepting.
    """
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
    """Compute the fleet-wide api-worker report line (issue #483).

    Returns ``None`` when no registered repo configures the ``api_worker``
    section (the line is omitted entirely in that case). Otherwise returns an
    ``ApiWorkerFleetReport`` with spend from a representative repo's ledger and
    a fleet-wide live-worker count.

    ``preloaded_configs`` is an optional ``repo_key -> config`` mapping for
    repos whose layered config the caller already loaded (e.g. ``fleet_loop``
    loads each selected repo's config for dispatch). When a repo_key is present
    in this map, its config is reused instead of re-loading from disk — this
    avoids a redundant per-repo config reload on every fleet pass. Repos absent
    from the map (unselected, or callers that don't preload) fall back to
    ``load_layered_config``. The preloaded config must be the raw layered
    config (the report only reads ``api_worker`` fields, so a caller-side
    ``replace(...)`` on unrelated fields is harmless).

    Near read-only: never settles or writes the ledger itself, but
    ``api_budget.load_ledger`` quarantines a corrupt ledger file (renames it to
    a ``.corrupt-*`` sibling) as a side effect of detecting it. That is the only
    filesystem mutation. All errors surface as report values (zeroed spend,
    zero live), never raised.

    ``now`` is the injectable clock used to derive the ledger's ``today`` key
    (issue #828): defaults to ``datetime.now(UTC)`` when not supplied, so
    production behavior is byte-identical. Without it, the day-granularity
    lookup below can miss a UTC-midnight boundary crossed between a caller
    writing the ledger and this function reading it.
    """
    from datetime import UTC, datetime

    from .api_budget import budget_status, ledger_path, load_ledger
    from .worker import iter_workers

    registry = _typed_registry(fleet_dir_override)
    if not registry.repos:
        return None

    enabled_k = 0
    configured_m = 0
    representative: tuple[str, OrchestratorConfig, RegisteredRepo] | None = None

    # Keep every successfully resolved config so the live-api count loop below
    # can honor devin.sessions_dir without re-loading per-repo config twice.
    repo_configs: dict[str, tuple[Path, OrchestratorConfig, RegisteredRepo]] = {}

    for repo in registry.repos:
        repo_root = repo.repo_root
        # Issue #3348: no recorded root is a stale entry, never the cwd.
        if repo_root is None or not repo_root.is_dir():
            continue
        config = preloaded_configs.get(repo.key) if preloaded_configs else None
        if config is None:
            loaded = repo.load_config(load=load_layered_config)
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

    assert representative is not None  # configured_m > 0 guarantees this
    _, rep_config, rep_repo = representative
    provider_name = rep_config.api_worker.provider

    # Spend from the representative repo's ledger (read-only).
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

    # Fleet-wide live api worker count. Reuse the layered configs resolved
    # above so devin.sessions_dir overrides (including the fleet-wide layer)
    # are honored and no redundant config load is performed.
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
    """Rebalance the host's running runner listeners across repos by demand.

    Runs before the autoscale prologue on purpose: reallocating existing
    capacity is free and instant, so it should be tried before deciding that
    the host needs *more* runners registered. A repo that looks starved often
    only needs a slot another repo is sitting on idle.

    This is host-wide rather than per-repo — the repo set comes from the
    ``.runner`` files under the managed root, not from the fleet registry, so a
    repo with runners on this host is covered whether or not it is registered
    for dispatch. Gated on ``runner_allocation.enabled``.

    Args:
        fleet_dir_override: Optional override for the fleet directory path.
        global_config: Global fleet configuration.
        dry_run: If True, plan without starting or parking anything.

    Returns:
        A list of attention event dicts for aggregation into the fleet digest.
    """
    events: list[dict[str, Any]] = []

    allocation = getattr(global_config, "runner_allocation", None)

    # Unconditional, before any branch. This line is the whole difference
    # between "the prologue ran and declined" and "the prologue was never
    # reached" — and #590 stayed unisolated for hours precisely because every
    # skip path lived inside a branch, so an absent log line was consistent
    # with both readings and could not be used as evidence either way. Logging
    # the resolved decision inputs here, where nothing can short-circuit past
    # them, means the next occurrence names its own cause.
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
        """Record an anomalous skip in the digest, not only in the log.

        The log is a host-local file that rotates and has been demonstrably
        lossy here; the digest is the structured surface operators actually
        read. A prologue that cannot act for a reason nobody chose belongs in
        the same place its errors go.
        """
        events.append(
            {
                "repo_key": "fleet",
                "type": "runner_allocation_skipped",
                "reason": reason,
            }
        )
        return events

    if global_config is None:
        # No global fleet config supplied at all — this is the documented default
        # of fleet_loop's parameter, not a disagreement between code and config,
        # so it must not be reported as an anomaly. Host-wide allocation has
        # nothing to read here; the entry line above already records that the
        # prologue was reached, which is the distinction #590 needed.
        logger.info("Fleet allocation prologue: not run — no global fleet config was supplied")
        return events
    if allocation is None:
        # The config object has no such section at all. That is not "the
        # operator left it off" — it means this process is holding a config
        # built by different code, or a load failure already fell back to
        # defaults. Either way the feature is silently absent, so say so.
        logger.warning(
            "Fleet allocation prologue: config object has no runner_allocation "
            "section (%s); allocation cannot run in this process",
            type(global_config).__name__,
        )
        return skipped(
            f"config object has no runner_allocation section ({type(global_config).__name__})"
        )
    if not allocation.enabled:
        # INFO, not DEBUG. This is the branch that makes the entire feature inert,
        # and the daemon runs at INFO, so a DEBUG line here is never written at
        # all: during issue #590 a host where allocation never ran was
        # indistinguishable from a converged one, and the absence of a log line
        # could not be used as evidence either way.
        # Name the fleet directory too — it identifies *which* config.yaml
        # governs, which is the thing an operator gets wrong when they set a
        # host-wide knob in a per-repo layer.
        # Deliberately log-only, unlike the other early returns: this is a state
        # the operator chose, so a digest entry every pass would be recurring
        # noise on any host that simply runs without allocation. The entry line
        # above already distinguishes it from "never reached", which was the
        # evidence gap that mattered.
        logger.info(
            "Fleet allocation prologue: not run — runner_allocation.enabled is false "
            "in the resolved config (fleet dir: %s)",
            fleet_dir(override=fleet_dir_override),
        )
        return events

    # Any existing repo root works as the gh working directory: the allocation
    # pass addresses every repo by explicit owner/name slug, so the cwd's git
    # identity is irrelevant. Only auth and a valid directory are needed.
    #
    # The gh anchor and the event-store path are independent concerns (issue
    # #603): the anchor only needs auth and a valid directory, whereas the
    # state_path decides which events.db records the host-wide allocation
    # event. Deriving state_path from the same registry entry that supplied the
    # anchor filed a host-wide fact under whichever repo happened to sort first
    # in the registry, and moved it when the registry order changed. The
    # fleet-level store is the correct target — it is the same one
    # ``supervisor_lifecycle`` already writes host-wide events to, and the
    # per-repo databases are disjoint from it by event scope.
    registry = _typed_registry(fleet_dir_override)
    anchor_root: Path | None = None
    for repo in registry.repos:
        candidate = repo.repo_root
        # Issue #3348: no recorded root is a stale entry, never the cwd.
        if candidate is not None and candidate.is_dir():
            anchor_root = candidate
            break

    # Host-wide allocation events go to the fleet-level events.db, not any
    # single repo's. ``log_event`` derives the database as
    # ``state_path.parent / "events.db"``, so a path inside ``fleet_dir()``
    # lands the events alongside the supervisor lifecycle events already there.
    # See ``supervisor_lifecycle.py:18-20`` for the same call convention.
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

    # ``fleet_dir()`` is subject to MSIX AppData redirection on this host, so
    # any write that lands there must go through the same virtualization guard
    # ``supervisor_lifecycle`` uses for its heartbeat writes (issue #624, see
    # also #590). The guard is warning-only and never blocks — it names where
    # the write actually landed so "I deployed it" cannot be reported when the
    # write forked a private copy invisible to daemons reading the same path
    # string. Called once before the pass rather than per-event: the first
    # ``log_event`` call creates the events.db file, and every subsequent write
    # to it lands in the same directory, so a single probe covers the whole
    # pass.
    warn_fleet_dir_virtualization_on_write(
        resolved_fleet_dir, context="writing fleet allocation events"
    )

    # Issue #927: run_allocation_pass_with_ci_fleet_guard forces dry_run when
    # the editable ci_fleet dependency's src/ tree has uncommitted changes, so
    # this pass plans and reports but never parks or starts a runner. See the
    # wrapper's docstring for why the guard lives there and not inline here.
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
        # Issue #958: the delegated pass (run_allocation_pass, not the local
        # pre-flight checks above) can decline without raising an error —
        # AllocationPassResult.skipped was going unread here. Pre-fix this
        # branch did not exist at all, so control fell through to the
        # started/parked/notes check below: with notes present (both current
        # ci_fleet skip branches populate them) the decline was misfiled as a
        # healthy no-op "runner_allocation" event — which the digest below
        # deliberately drops as noise — and with no notes it produced nothing.
        # Either way the decline reached neither the notify digest nor
        # events.db.
        #
        # AllocationPassResult carries no dedicated reason field (that lives
        # only in the state file the pass writes), but both current ci_fleet
        # skip branches populate `notes` with the reason, so surface that
        # instead of re-reading the state file we would just race. Falls back
        # to a generic reason if a future ci_fleet branch ever returns
        # skipped=True with empty notes, so a decline is never silent purely
        # because notes happened to be empty.
        reason = (
            "; ".join(result.notes)
            if result.notes
            else (
                "delegated allocation pass declined (reason not exposed on AllocationPassResult)"
            )
        )
        logger.info("Fleet allocation prologue: skipped - %s", reason)
        # Durable record in the fleet-level events.db, not just the in-memory
        # digest that feeds notify sinks — mirrors _record_lane_failure_event's
        # attention-event + log_event pairing just above. The fleet-level path
        # is always available here (it is derived from fleet_dir, not from a
        # registry entry's state_dir), so a decline is always durably recorded
        # regardless of which repo anchored the gh client (issue #603).
        log_event(
            fleet_state_path,
            "runner_allocation_skipped",
            {"reason": reason, "source": UNATTENDED_ALLOCATION_SOURCE, "dry_run": dry_run},
        )
        return skipped(reason)

    # Report the inputs alongside the outcome: "started=0 parked=0" is the correct
    # result for a converged host *and* for one pointed at the wrong managed_root
    # or running under a budget the operator did not intend. Without the budget and
    # root, a healthy no-op and a misconfigured no-op read identically.
    logger.info(
        "Fleet allocation prologue: started=%d parked=%d notes=%d (budget=%d, managed_root=%s)",
        result.started,
        result.parked,
        len(result.notes),
        allocation.max_running_runners,
        allocation.managed_root or getattr(runner_scaling, "managed_root", "") or "(unset)",
    )

    # Only surface an event when something actually moved or a bound was hit;
    # a balanced host should not add noise to every digest.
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

    # Issue #763: surface sustained capacity starvation as an operator-visible
    # escalation. The allocator correctly declines to mint registrations (it
    # can only move already-configured listeners), so a repo pinned at its
    # registered capacity while budget sits idle is permanently unsatisfiable
    # by allocation alone -- and before this, that conclusion lived only in a
    # log line and a per-pass ``notes`` entry the digest deliberately drops.
    # This runs on the plan the pass just computed (``result.plan`` is present
    # here: the error and skipped branches above returned early), is gated on
    # ``not dry_run`` inside the detector for the same side-effect reason the
    # allocation pass's hysteresis persist is, and is inert when the section is
    # disabled or the config object predates the field.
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
    """Run autoscale decision as a prologue to fleet bash-rats.

    This is an opt-in prologue phase that:
    - Loads fleet-wide runner totals
    - Runs the autoscale decision function
    - Executes scale actions if not in dry-run mode
    - Returns attention events for the digest

    Args:
        fleet_dir_override: Optional override for the fleet directory path.
        global_config: Global fleet configuration.
        dry_run: If True, print decisions without executing.

    Returns:
        A list of attention event dicts for aggregation into the fleet digest.
    """
    events: list[dict[str, Any]] = []

    # Check if autoscale prologue is enabled
    runners_config = getattr(global_config, "runners", None)
    if not runners_config or not getattr(runners_config, "fleet_autoscale_prologue", False):
        return events

    # Check if runner_scaling is enabled
    runner_scaling = getattr(global_config, "runner_scaling", None)
    if not runner_scaling or not runner_scaling.enabled:
        logger.info("Fleet autoscale prologue: runner_scaling not enabled, skipping")
        return events

    # Pick a representative repo with runner_scaling enabled. Its runtime config
    # is used for the fleet-wide runner count (all repos share the same retry
    # knobs) and for the subsequent autoscale observation/actions.
    registry = _typed_registry(fleet_dir_override)

    representative_repo = None
    for repo in registry.repos:
        repo_root = repo.repo_root
        # Issue #3348: no recorded root is a stale entry, never the cwd.
        if repo_root is None or not repo_root.exists():
            continue

        # Load per-repo config to check if runner_scaling is enabled
        config = repo.load_config(load=load_layered_config)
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

    # Load fleet-wide runner totals using the representative repo's runtime config
    total_runners, total_busy_runners, skipped_repos = count_fleet_runners(
        fleet_dir_override, runtime=config.runtime
    )
    fleet_totals = FleetTotals(
        total_runners=total_runners,
        total_busy_runners=total_busy_runners,
    )

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    gh = GitHub(repo_root=repo_root, runtime=config.runtime, dry_run=dry_run)

    # Observe current pool state
    state = observe_runner_pool(
        gh.ci_fleet_client(), config.runner_scaling, state_dir=paths.root, dry_run=dry_run
    )

    # Check cooldown and idle duration
    in_cooldown = is_in_cooldown(paths.root, config.runner_scaling.cooldown_minutes)
    is_idle_for_duration = is_pool_idle_for_minutes(
        paths.root, config.runner_scaling.idle_scale_down_minutes
    )

    # Run the pure decision function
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

    # In dry-run mode, just log the decision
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

    # Execute the decision
    if decision.action == ScaleAction.UP:
        # Affinity knobs (issue: ci_runners #92 companion) — sourced from the
        # same runner_allocation section launch_runner_listener's callers use,
        # never hardcoded. 0/0 (the section's defaults) is a no-op downstream.
        # Requires ci_runners #92 merged and deployed: the currently installed
        # ci_fleet.provision_runner does not yet accept these kwargs.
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
    """Extract attention-worthy events from a per-repo CommandResult.

    This reads only the already-returned CommandResult.data from each per-repo
    loop() call (e.g. stalled, errors, health-transition fields) and does not
    re-query anything.

    Args:
        repo_key: The repo key for this result.
        result: The CommandResult from a per-repo loop() call.

    Returns:
        A list of attention event dicts for aggregation into the fleet digest.
    """
    events: list[dict[str, Any]] = []
    data = result.data

    # Extract stalled sessions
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

    # Extract errors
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

    # Extract launch failures from dispatch lanes. `loop()` nests per-stage
    # CommandResult data under "dispatch"/"dispatch_rework"/"dispatch_reviews";
    # `fleet_loop(work_only=True)` passes a dispatch sub-dict directly. Walk both
    # the result itself and the nested sub-results so worker/rework/reviewer
    # launch failures reach the fleet attention digest.
    launch_failures = _collect_launch_failures(repo_key, data)
    events.extend(launch_failures)

    # Extract live-worker redispatch averted outcomes (issue #506)
    # These are reported at the top level for work_only dispatch() and nested
    # under "dispatch" for full loop() results.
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
    # Extract review verdict reaper results. `dispatch_reviews` carries
    # `recorded_verdicts`/`missed_verdicts` lists; `loop()` nests them under the
    # "dispatch_reviews" key. Surfacing both recorded and missed verdicts in the
    # digest makes a silent 0%-recording-rate regression visible to the heartbeat.
    verdict_events = _collect_review_verdict_events(repo_key, data)
    events.extend(verdict_events)

    # Issue #1088: surface an escalated-label repair sweep that could not reach
    # GitHub. A subject whose ``issue_view`` raised has NOTHING written for it in
    # state.json -- deliberately, so it retries next pass -- which makes the
    # digest the only push-based surface that can tell a fleet with N permanently
    # unreachable escalated issues from a healthy idle one. Without it the
    # ``errored`` list is only discoverable by someone already querying events.db,
    # and the whole point of #1088 is that a safety net went inert for eight days
    # with nothing saying so.
    events.extend(_collect_escalated_label_repair_events(repo_key, data))

    # Extract health transitions (if present from #161/#165)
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

    # Extract lock/deferral skips (state_lock_busy, supervisor_lock_held,
    # graphql_rate_limit) surfaced by OrchestratorApp public methods. loop()
    # nests the per-stage CommandResult data under "intake"/"dispatch"/
    # "dispatch_rework"/"dispatch_reviews", so we collect skip reasons from
    # the top-level result as well as those nested sub-results.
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
    """Collect all lock/deferral skip reasons from a result and its nested sub-results."""
    reasons: set[str] = set()
    _add_skip_reasons(data, reasons)
    for sub_key in ("intake", "dispatch", "dispatch_rework", "dispatch_reviews"):
        sub_data = data.get(sub_key) if isinstance(data, dict) else None
        if isinstance(sub_data, dict):
            _add_skip_reasons(sub_data, reasons)
    return reasons


def _add_skip_reasons(data: dict[str, Any], reasons: set[str]) -> None:
    """Add any skip reason present in a flat result dict to the set."""
    skip_reason = data.get("reason") or data.get("deferred_reason")
    if data.get("pass_skipped") or data.get("state_lock_busy") or skip_reason in _SKIP_REASONS:
        reasons.add(skip_reason or "state_lock_busy")


def _collect_escalated_label_repair_events(repo_key: str, data: Any) -> list[dict[str, Any]]:
    """Collect FAILED escalated-label repairs from a result and nested dispatch_reviews.

    ``dispatch_reviews`` returns ``escalated_labels_repaired``; ``loop()`` nests it
    under the ``dispatch_reviews`` key, and the ``review_dispatch.enabled``-disabled
    early return reports it too -- which is the only path a deployed fleet takes.
    Both are walked, mirroring ``_collect_review_verdict_events``.

    Only ``errored`` (the GitHub call raised) and ``failures`` (``transition()``
    returned non-APPLIED) produce an entry. A *successful* repair deliberately does
    not, for the same reason ``runner_allocation`` is excluded from the digest in
    ``_build_fleet_attention_digest``: it is a self-healed success, the digest is
    for things needing attention, and events.db already carries it. ``deferred`` is
    likewise silent -- it is the per-pass cap converging normally, not a fault.

    The emitted type ends in ``_error`` so the generic fallback in
    ``_build_fleet_attention_digest`` renders it at ``health="ERROR"`` without
    needing its own branch (issue #590 made that fallback non-dropping).
    """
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
                # AttentionEntry requires an issue number; the first affected
                # subject anchors the entry and the full lists are in the message,
                # since one sweep can cover up to the per-pass cap.
                "issue_number": (errored or failures)[0],
                "type": "escalated_label_repair_error",
                "error": (
                    # Issue #1266: the owed label is human_needed for a
                    # judgment escalation but operator_queue for a
                    # mechanical one -- this aggregates possibly-mixed
                    # subjects into one message, so name the edge (shared by
                    # both) rather than hardcoding one specific label.
                    "escalated-label repair edge still owed -- "
                    f"{len(errored)} unreachable {errored}, "
                    f"{len(failures)} not applied {failures}"
                ),
            }
        )
    return events


def _collect_review_verdict_events(repo_key: str, data: Any) -> list[dict[str, Any]]:
    """Collect review verdict reaper results from a result and nested dispatch_reviews.

    ``dispatch_reviews`` returns ``recorded_verdicts`` and ``missed_verdicts``;
    ``loop()`` nests them under the ``dispatch_reviews`` key. Both recorded
    (heartbeat confirmation) and missed (regression signal) verdicts become
    attention events so a future silent 0%-recording-rate regression is caught.
    """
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
    """Add recorded/missed review verdict events from a flat result dict."""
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
        # Issue #1354: preserve the terminating-cause dict so fleet-level
        # attention events carry the same diagnosable cause as the
        # state.json ``review_verdict_missed`` event. Absent on misses from
        # the record_review-failure path (a different failure class) and on
        # older records predating the cause-capture instrumentation.
        cause = verdict.get("cause")
        if cause is not None:
            event["cause"] = cause
        # Issue #2476: misses from the record_review refusal path carry the
        # refusal's free-text message in ``detail`` (``reason`` is the stable
        # token). ``_build_fleet_attention_digest`` renders ``detail`` as the
        # entry's ``last_log_line`` when present, so the digest keeps its
        # human-readable context.
        detail = verdict.get("detail")
        if detail is not None:
            event["detail"] = detail
        events.append(event)


def _collect_launch_failures(repo_key: str, data: Any) -> list[dict[str, Any]]:
    """Collect worker/rework/reviewer launch failures from a result and its nested sub-results.

    Mirrors ``_collect_skip_reasons`` but walks the ``dispatch``/``dispatch_rework``/
    ``dispatch_reviews`` sub-dicts that carry per-issue/per-PR failure text.
    """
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
    """Add any worker/rework/reviewer launch failure present in a flat result dict.

    ``dispatch`` and ``dispatch_rework`` store issue-keyed ``failures`` maps;
    ``dispatch_reviews`` stores a PR-keyed ``failed`` list. Both shapes are
    normalized to ``{"repo_key": ..., "type": "error", "issue_number"/"pr": ..., "error": ...}``.

    Issues deferred by the concurrency cap are not launch failures, so they
    are excluded from ``failures`` maps by matching the reason string
    ``_build_failure_map`` writes for them (``DEFERRED_BY_CONCURRENCY_REASON_PREFIX``)
    -- not by cross-referencing the ``deferred_by_concurrency`` list, which is
    truncated to a fixed number of examples in the persisted payload (issue
    #1005) while this ``failures`` map is not. A set-membership check against
    the truncated list would silently re-report the Nth+ deferred issue as a
    genuine launch failure.
    """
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


# Event types whose AttentionEntry represents a persistent health state of an
# issue/worker (STALLED/ERROR/REPAIRED-style). Only these are subject to
# cross-pass transition dedup: a persistent ERROR must not re-fire with
# ``previous_health: null`` every pass (issue #554). Occurrence-style events
# (review_verdict_recorded, review_verdict_missed, skipped,
# live_worker_redispatch_averted, and the operational fallback entries) are
# one-shot confirmations whose health string is constant by construction, so
# deduping them would collapse the recorded-verdict heartbeat and silently drop
# repeat missed-verdict signals (PR #669 review).
_PERSISTENT_HEALTH_EVENT_TYPES = frozenset({"stalled", "error", "health_transition"})


def _emit_fleet_transition(
    notify_config: Any,
    entry: AttentionEntry,
    fleet_dir_override: str | None,
    *,
    persistent: bool = True,
) -> None:
    """Emit a single fleet attention entry as a digest.

    By default this wraps ``_filter_fleet_health_transitions`` so a
    persistent condition (e.g. a recurring self-deploy ERROR) does not
    re-fire with ``previous_health: null`` every supervisor pass (issue #554).
    Only emits when the entry represents a real transition vs the persisted
    baseline.

    Set ``persistent=False`` for occurrence-style events (e.g. supervisor
    lifecycle kills) that must alert every time instead of being deduped.
    """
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
    """Convert fleet-aggregated event dicts into a single AttentionDigest.

    Fleet events are already-flattened per-repo dicts (stalled / error /
    health_transition / review_verdict_recorded / review_verdict_missed)
    produced by ``_extract_attention_events``. This maps
    each one onto the real #166 ``AttentionEntry`` schema so the fleet pass
    can go through the same ``emit_digest`` sink pipeline as a single-repo
    pass, rather than re-deriving its own notification format.

    ``issue_number`` is required by ``AttentionEntry``; events that carry no
    issue number (e.g. PR errors) fall back to ``-1`` as a sentinel so they
    still surface in the digest instead of being silently dropped.

    When ``state_file`` is provided, the entries are filtered through
    ``_filter_fleet_health_transitions`` so persistent-health entries
    (``stalled``/``error``/``health_transition``) emit only on real transitions
    vs the last-persisted baseline, while occurrence-style entries
    (``review_verdict_recorded``/``review_verdict_missed``, ``skipped``,
    ``live_worker_redispatch_averted``, operational fallback) pass through
    every pass — collapsing those would defeat the recorded-verdict heartbeat
    (PR #669 review). Without ``state_file`` every pass re-fires the same
    entries with ``previous_health: null`` (issue #554). The returned digest
    always carries the post-filter entries; callers that pass ``state_file``
    should still check ``digest.transitions`` for emptiness before emitting.

    ``observed_repo_keys`` (issue #817 item 2) is forwarded to
    ``_filter_fleet_health_transitions`` so a persistent baseline key whose
    issue was genuinely re-checked this pass and found healthy is reconciled
    away instead of latching at its last unhealthy value forever -- see that
    function's docstring for the exact semantics.

    ``registered_repo_keys`` (issue #1755) is likewise forwarded so a key
    whose repo is no longer in the fleet registry at all is garbage-collected
    rather than retained forever -- ``observed_repo_keys`` alone can never
    clear it, since only registry members run lanes. ``None`` (or an empty
    set) disables that GC; ``fleet_loop`` passes ``None`` whenever the
    registry cannot be positively read as non-empty.
    """
    entries: list[AttentionEntry] = []
    # Parallel to ``entries``: True for persistent-health event types subject
    # to cross-pass dedup, False for occurrence-style events that emit every
    # pass. See ``_PERSISTENT_HEALTH_EVENT_TYPES``.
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
                    # Issue #2476: ``reason`` is now the stable token; the
                    # human-readable refusal message rides in ``detail``.
                    last_log_line=event.get("detail") or event.get("reason"),
                    pid=None,
                )
            )
            persistent_mask.append(is_persistent)
        elif event_type == "runner_allocation":
            # Deliberately not in the digest — unlike the accidental drops the
            # fallback below exists to prevent. This is the allocator's *success*
            # event, and the attention digest is for things needing attention.
            #
            # It also cannot be left to the fallback: the prologue emits it when
            # anything moved *or any note was produced*, and the notes include
            # standing advisory conditions that persist for as long as the condition
            # does ("holding 4 surplus slot(s) — slack for 0/3 pass(es)", "demand 7
            # exceeds its 2 registered runner(s)"). Verified against this host's
            # events.db: every recorded pass carried a note while moving no slots, so
            # rendering it would put a near-identical entry in every 5-minute digest.
            # The event stays in events.db and the prologue logs its inputs at INFO,
            # which is where standing conditions belong.
            continue
        elif event_type == CAPACITY_STARVATION_ESCALATION_KIND:
            # Issue #763: the sustained-window capacity-starvation
            # escalation. This is occurrence-style, not persistent-health: the
            # detector is edge-triggered per episode (its sidecar's
            # ``escalated`` flag suppresses re-firing), so the event only
            # reaches this list on the single pass the window is crossed --
            # it must not be deduped by ``_filter_fleet_health_transitions``,
            # which would collapse the one real rising edge into silence.
            # ``adapter_kind`` carries the starved repo so an operator can see
            # *which* repo is starving, not just "fleet".
            entries.append(build_capacity_starvation_attention_entry(event))
            persistent_mask.append(False)
        else:
            # Visible by default. This chain used to end here, so any event type
            # without an explicit branch was dropped silently — which is how the
            # prologue's own ``runner_allocation_error`` never reached the digest
            # despite being emitted correctly (issue #590). Making the fallback
            # generic means adding an event type can no longer make it invisible;
            # forgetting a branch costs a less specific entry, not a lost signal.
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
    """Resolve the per-repo ``state.json`` path for a lane that failed to start.

    A lane failure (e.g. ``load_layered_config`` raising ``ConfigError``) can
    happen before ``runtime_paths()`` is reachable, so this cannot use the
    configured ``runtime.state_dir`` the way a healthy pass does. Instead it
    mirrors ``_take_fleet_snapshot``'s precedent: prefer the fleet registry's
    recorded ``state_dir`` (written by a prior successful ``touch_repo()``),
    falling back to the conventional default for a repo that has never
    registered successfully.

    Note this can diverge from ``runtime_paths(...).state_file`` for a repo
    whose config overrides ``runtime.state_dir`` to a non-default path *and*
    has no registry ``state_dir`` recorded yet (e.g. its very first pass) —
    the event would be recorded at the default location, and a doctor check
    reading the configured path would not find it until the repo registers
    successfully once. This is the same divergence class layout.py's
    docstrings warn about; it is not fully closable here since the whole
    point of this helper is to work when config load has failed.
    """
    state_dir_str = entry.get("state_dir")
    state_root = Path(state_dir_str) if state_dir_str else layout.default_state_root(repo_root)
    return layout.state_file_path(state_root)


def _record_lane_failure_event(
    repo_root: Path,
    repo_key: str,
    entry: dict[str, Any],
    error_message: str,
) -> None:
    """Durably record a lane-startup failure to the repo's own events.db (#6-G).

    ``log_event`` is best-effort and no longer raises on directory-creation
    failures now that ``instrumentation._get_db`` catches ``OSError`` from
    ``mkdir`` (#746). A failure to *record* a lane failure must never itself
    break the per-repo isolation boundary this is called from (D-4) — the
    caller has already logged the real error via ``logger.exception``.
    """
    state_path = _lane_failure_state_path(repo_root, entry)
    log_event(
        state_path,
        "fleet_pass_config_error",
        {"repo_key": repo_key, "error": error_message},
        repo=repo_key,
    )


def _parse_registry_timestamp(ts: str | None) -> datetime.datetime | None:
    """Parse a fleet registry ISO-8601 timestamp into a timezone-aware datetime.

    Registry timestamps are written by ``touch_repo`` as
    ``datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")``
    — e.g. ``"2026-08-21T12:00:00Z"``. Returns ``None`` for a missing or
    unparseable value so the caller can treat it as "not old enough to prune"
    rather than crashing the pass.
    """
    if not ts:
        return None
    try:
        # fromisoformat handles the "Z" suffix from Python 3.11+; for older
        # versions the +00:00 form is used. Both produce a tz-aware datetime.
        normalized = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        return None


def _prune_stale_registry_entries(
    fleet_json_path: Path,
    stale_keys: list[str],
    grace_days: int,
    now: datetime.datetime,
) -> list[str]:
    """Prune stale registry entries past their grace period from fleet.json.

    Issue #1372: a stale entry (repo_root no longer exists) is skipped every
    pass and reported separately, but it should not live in the registry
    forever. After ``grace_days`` without a successful ``touch_repo`` (i.e.
    ``last_seen`` older than ``now - grace_days``), the entry is removed from
    fleet.json under ``state_lock``. The write is atomic (``save_state`` uses
    temp-file + ``replace()``).

    ``grace_days == 0`` disables pruning: stale entries are skipped but never
    removed. Returns the list of repo keys actually pruned (for event logging).
    Never raises — a prune failure is logged and the pass continues.
    """
    if not stale_keys or grace_days <= 0:
        return []

    cutoff = now - datetime.timedelta(days=grace_days)
    pruned: list[str] = []

    try:
        with state_lock(fleet_json_path):
            data = _load_registry(fleet_json_path)
            repos = data.get("repos", {})
            for key in stale_keys:
                entry = repos.get(key)
                if entry is None:
                    continue
                last_seen = _parse_registry_timestamp(entry.get("last_seen"))
                # No last_seen or unparseable -> treat as not old enough to
                # prune (conservative: never prune what we cannot date).
                if last_seen is None or last_seen > cutoff:
                    continue
                del repos[key]
                pruned.append(key)
            if pruned:
                data["repos"] = repos
                save_state(fleet_json_path, data)
    except Exception:
        logger.exception("Failed to prune stale fleet registry entries")
        return []

    return pruned


def _fleet_notify_config(global_config: Any) -> Any:
    """Return the fleet supervisor's effective notify config (issue #1899).

    The global layered ``NotifyConfig.file_path`` keeps the "" sentinel
    ("derive from ``runtime.state_dir``"): only ``paths.resolved_layout``
    substitutes it, per repo. The fleet supervisor has no repo root, so the
    raw value reaches ``emit_digest`` -- where every emit fails
    "file_path is empty" -- and ``report_notify_resolution``, which then
    flags the documented default as a misconfiguration. Anchoring the
    sentinel at the supervisor's own bookkeeping root
    (``supervisor_runtime_paths`` -- the fleet-level equivalent of
    ``resolved_layout``'s ``repo_root`` anchor) gives the report, the
    per-pass staleness probe, and every emit one real digest path.
    ``None``/missing sections pass through as ``None``.
    """
    notify_config = getattr(global_config, "notify", None) if global_config else None
    if notify_config is None:
        return None
    state_dir = getattr(getattr(global_config, "runtime", None), "state_dir", "")
    state_root = supervisor_runtime_paths(state_dir or layout.DEFAULT_STATE_DIR).root
    return resolve_fleet_notify(notify_config, state_root)


# Issue #2142: wind-down allowance added to the remaining pass budget when
# waiting on lanes, so a lane that stops cooperatively at the deadline can
# still be harvested rather than reported as an overrun.
_LANE_DRAIN_GRACE_SECONDS = 30.0


def fleet_loop(
    fleet_dir_override: str | None = None,
    global_config: Any = None,  # GlobalConfig from #159, but we don't have the type yet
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
) -> CommandResult:
    """Run a fleet pass across all (or selected) registered repos.

    This composes the existing single-repo pass (intake -> dispatch -> review -> merge)
    across multiple repos under one global concurrency budget, ending in one
    consolidated attention digest emitted via the notifier.

    Args:
        fleet_dir_override: Optional override for the fleet directory path.
        global_config: GlobalConfig from #159 (optional, for #166 notifier integration).
        repos: Optional tuple of repo keys to select explicitly. If None, all
            registered repos are processed in oldest-last_seen order.
        limit: Optional per-repo limit for dispatch.
        merge: Whether to merge ready PRs (None = use config default).
        dry_run: If True, pass dry_run to every per-repo GitHub/OrchestratorApp.
        work_only: If True, run dispatch-only path (no review/merge), analogous
            to single-repo 'work' vs 'bash-rats'.
        ensure_labels: If True, run the idempotent LabelConfig-derived label
            ensure (issue #1339) for each repo before its lane. The supervisor
            passes this on its first pass only, so a new ``LabelConfig`` field
            converges to its label within one startup/pass with no operator
            action. Failures are recorded as events per repo, never raised,
            and never block the lane.
        drain: If True (issue #1716, ``fleet stop --drain``), suppress all
            new launches while the reap/review/merge lanes still run —
            see ``fleet_stop.apply_fleet_drain_config`` and the forced
            ``limit=0`` at the dispatch call sites below.
        now: Injectable clock (issue #822/#828) used for stale-entry grace
            period computation (issue #1372). Defaults to
            ``datetime.now(UTC)`` when not supplied, so production behavior is
            byte-identical. Without it, the prune-after-grace test cannot
            control the cutoff deterministically.
        deadline_seconds: Cooperative in-pass wall-clock budget (issue #1832).
            When elapsed time since the pass started reaches this bound, the
            pass stops starting new prologue steps/repo lanes and returns
            cleanly with the remainder recorded under ``data["deferred"]``,
            instead of running unboundedly until an external watchdog kills
            the whole supervisor. Since issue #1948 the predicate is also
            threaded into each lane (``app.loop``/``gh.run``), so a lane in
            flight cuts short at its yield points and reports
            ``data["deadline_deferred"]`` -> ``deadline_partial_repo_keys``
            instead of overrunning by its remaining GitHub calls. ``None``
            or <= 0 disables enforcement (the pass always runs every
            prologue/repo, matching pre-#1832 behavior) -- the supervisor
            always passes its configured
            ``FleetSupervisorConfig.max_pass_runtime_seconds`` (nonzero by
            default), so this only goes unenforced for direct/CLI callers
            that do not pass it.
        pass_clock: Injectable monotonic clock for the deadline check, so
            tests can control elapsed time without a real sleep. Defaults to
            ``time.monotonic``.
        ignore_pause: ``--ignore-pause`` (issues #2660, #2766): each lane's
            app skips the worker-launch pause gate. Only the one-shot CLI
            entrypoints set it; the supervisor never does, so a pause written
            part-way through a fleet pass stops its remaining launches.

    Returns:
        A CommandResult with per-repo results and the consolidated digest.
    """
    pass_started_at = pass_clock()

    def _deadline_exceeded() -> bool:
        if not deadline_seconds or deadline_seconds <= 0:
            return False
        return (pass_clock() - pass_started_at) >= deadline_seconds

    if now is None:
        now = datetime.datetime.now(datetime.UTC)

    # Load fleet registry with state_lock guard
    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    registry = _load_registry(fleet_json_path)
    typed_registry = FleetRegistry.from_mapping(
        registry, path=fleet_json_path, fleet_dir_override=fleet_dir_override
    )
    policy = LanePolicy(dry_run=dry_run, drain=drain, ignore_pause=ignore_pause)

    # Select repos in the appropriate order
    selected = _select_repos(registry, repos)

    per_repo_results: dict[str, CommandResult] = {}
    attention_events: list[dict[str, Any]] = []
    # repo_keys whose lane actually ran app.loop()/app.dispatch() to
    # completion this pass -- i.e. every issue that repo tracks was genuinely
    # looked at. Threaded into _build_fleet_attention_digest so a healthy
    # issue's stale health-baseline entry can be reconciled away instead of
    # latching forever (issue #817 item 2). A repo that was skipped (missing
    # repo_root, supervisor lock held) or raised is deliberately excluded --
    # absence of a check is not evidence of health.
    observed_repo_keys: set[str] = set()
    orphan_sweep_calls = 0
    # Collect each selected repo's raw layered config so the api-worker fleet
    # report below can reuse it instead of re-loading every config each pass
    # (issue #483 review: redundant per-repo config reload each fleet pass).
    # The raw config is captured before the notify-silencing replace() below;
    # the report only reads api_worker fields, which that replace never touches.
    loaded_configs: dict[str, OrchestratorConfig] = {}
    retired_by_key: dict[str, bool] = {}
    retired_quiescent_keys: list[str] = []

    # Issue #1078: fleet-level state path for per-repo lane liveness events.
    # Each repo's lane completion is recorded here so an operator can query the
    # fleet-level events.db (not each repo's individual events.db) to see when
    # each repo's lane last ran — closing the diagnostic trap where the shared
    # fleet log shows no lines for a repo whose lane is merely late.
    resolved_fleet_dir = fleet_dir(override=fleet_dir_override)
    fleet_state_path = layout.state_file_path(resolved_fleet_dir)

    # Issue #1859: dead-man's switch for the notify file sink, checked at the
    # top of every pass. Cheap (one stat) and edge-latched inside the helper;
    # skipped entirely when notify is off or the sink is not ``file``.
    # Issue #1899: the sentinel-resolved config (see _fleet_notify_config) so
    # the probe and the consolidated emit below share the real digest path.
    notify_config = _fleet_notify_config(global_config)
    if notify_config is not None and getattr(notify_config, "enabled", False):
        check_notify_digest_freshness(notify_config, fleet_state_path)

    # Issue #1976: deprecated-config-key retirement sweep — once per pass,
    # before lanes start so a deadline-cut pass still gets it.
    attention_events.extend(
        _run_fleet_config_retirement_sweep(fleet_dir_override, global_config, dry_run, now)
    )

    # Issue #1372: stale registry entries (repo_root no longer exists) are
    # collected during the pass for prune-after-grace processing. They are
    # skipped (not counted as failures) and reported via a warning-level event
    # into the daemon's own events.db — never into the dead entry's state_dir.
    stale_keys: list[str] = []

    # Issue #1832: repos the in-pass deadline pushed out of this pass without
    # even starting their lane. Excluded from per_repo_results (the lane
    # genuinely never ran -- distinct from a "pass_skipped" stale entry) and
    # from the last_seen rotation touch below, so they sort first next pass
    # instead of a slow repo starving the same later repos every time.
    deferred_repo_keys: list[str] = []
    deferred_autoscale_prologue = False
    # Issue #1948: lanes that STARTED but were cut short mid-pass by the
    # in-pass deadline (result carries data["deadline_deferred"]). Distinct
    # from deferred_repo_keys -- these ran partially -- collected so the
    # pass-level deferred event/result can attribute them per repo.
    deadline_partial_repo_keys: list[str] = []
    # repo_keys whose lane actually reached the point of being attempted this
    # pass (i.e. neither stale-skipped nor deadline-deferred). Bumped to "now"
    # in the fleet registry after the pass so oldest-last_seen-first ordering
    # rotates: an attempted repo (including the slow one that ate the
    # deadline) sorts toward the back next pass, a deferred one keeps its old
    # timestamp and sorts toward the front (issue #1832).
    touched_repo_keys: list[str] = []

    # Run runner prologues if enabled (only for full loop, not work-only).
    # Allocation first: moving an idle slot to a starved repo is free, so it
    # runs before autoscale decides the host needs more runners registered.
    if not work_only:
        harness_auth_block.run_fleet_pass(  # issue #2810 episode step; no-op w/o a block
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
            # Cooperative cutoff (issue #1832): the allocation prologue alone
            # already consumed the pass's whole budget. Skip starting the
            # autoscale prologue and every repo lane below rather than
            # running unboundedly until the external wedge-kill watchdog
            # terminates the entire supervisor process.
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

    def _record_repo_lane_error(
        repo_key: str,
        repo_root: Path,
        entry: dict[str, Any],
        exc: Exception,
    ) -> None:
        """Render a lane exception into the same per-repo error shape the
        pre-#1934 serial loop produced (issues #738, #6-G).

        Per-repo isolation: catch any provider/logic failure at the lane
        boundary and continue. Keep the rest of the fleet pass alive instead
        of crashing on one unclassified exception. The exception type is part
        of the message and the full traceback goes to the log — an
        unclassified failure must stay diagnosable.

        Issue #738: this is the only per-repo construction site that
        represents a genuine lane crash (app.loop() never ran to
        completion). Mark it distinctly from the non-fatal ok=False
        conditions app.loop() returns for (PR errors, the unauthorized-
        merge tripwire, etc.) so the supervisor headline can split
        "errored" from "completed with conditions" instead of painting
        both red under one "failed" count.
        """
        error_message = f"{type(exc).__name__}: {exc}"
        per_repo_results[repo_key] = CommandResult(
            False, f"fleet pass error: {error_message}", {"errored": True}
        )
        try:
            raise exc
        except Exception:
            logger.exception("Error processing repo %s", repo_key)
        # #6-G: the two lines above are an in-process dict and a line in a
        # dated flat-text log — neither reaches events.db, state.json, or
        # the fleet digest, since _extract_attention_events() below only
        # runs for a lane that returned a result. A repo whose lane fails on
        # every pass (e.g. a config-load ConfigError, cw#... 2026-07-29)
        # was previously invisible to everything except that log line.
        # Reuse the existing "error" AttentionEntry branch (health=ERROR,
        # already desktop-toast-eligible via _DESKTOP_SEVERITIES) so this
        # works on exactly the path where app.loop() never ran, and
        # durably record it so `charlie doctor` and
        # query_events(level="error") can see it even after the digest's
        # cross-pass dedup stops re-emitting the same standing failure.
        attention_events.append({"repo_key": repo_key, "type": "error", "error": error_message})
        _record_lane_failure_event(repo_root, repo_key, entry, error_message)

    # Issue #1934: two-phase lane execution. Phase 1 (this loop) does each
    # repo's deterministic prep on the calling thread -- deadline check,
    # stale-entry handling, config load, lock acquisition, GitHub client /
    # OrchestratorApp construction -- then submits the lane body
    # (_run_fleet_repo_lane) to a bounded pool and keeps every shared
    # aggregate (per_repo_results, attention_events, loaded_configs,
    # observed/touched/deferred lists) single-threaded in selection order.
    # Futures are resolved strictly in selection order -- either while
    # throttling a full pool mid-submission or in the post-loop drain -- so
    # result ordering and instrumentation are identical to the serial loop.
    # The supervisor lock a lane acquires in phase 1 stays held until its
    # lane body returns, exactly as before.
    lane_concurrency = max(1, min(len(selected), _resolve_fleet_lane_concurrency(global_config)))
    # Issue #2142: outstanding lane futures, harvested in COMPLETION order via
    # concurrent.futures.wait so one slow lane cannot hold back the rest. The
    # _selected_order sort below restores selection order for the results.
    outstanding: dict[Future[CommandResult], tuple[str, dict[str, Any], Path, float]] = {}

    def _wait_budget() -> float | None:
        """Seconds a lane wait may block: the remaining pass budget plus a
        wind-down grace for lanes that stop cooperatively at the deadline.
        ``None`` (wait indefinitely) when the pass has no deadline."""
        if not deadline_seconds or deadline_seconds <= 0:
            return None
        remaining = deadline_seconds - (pass_clock() - pass_started_at)
        return max(0.0, remaining) + _LANE_DRAIN_GRACE_SECONDS

    def _harvest_lane(
        future: Future[CommandResult],
        repo_key: str,
        entry: dict[str, Any],
        repo_root: Path,
        repo_lane_start: float,
    ) -> None:
        """Fold one FINISHED lane future into the pass aggregates.

        Runs only on the calling thread and only for a done future, so
        per_repo_results is written at collection time and a lane left
        running past the drain deadline can never write into it later.
        """
        nonlocal orphan_sweep_calls
        try:
            result = future.result()
        except Exception as exc:
            _record_repo_lane_error(repo_key, repo_root, entry, exc)
        else:
            per_repo_results[repo_key] = result
            attention_events.extend(_extract_attention_events(repo_key, result))
            if result.data.get("deadline_deferred"):
                # Issue #1948: a lane cut short mid-pass did NOT observe
                # every tracked issue -- same "absence of a check is not
                # evidence of health" rule as skipped/errored lanes.
                deadline_partial_repo_keys.append(repo_key)
            else:
                observed_repo_keys.add(repo_key)

            # Count orphan sweep calls (B6a interaction)
            # Each loop() call internally triggers orphan sweep via
            # _sweep_orphan_processes_for_dead_sessions
            # We count this as a metric for the follow-up optimization
            if not work_only:
                orphan_sweep_calls += 1
        logger.info(
            "fleet pass lane elapsed: lane=%s elapsed_seconds=%.1f",
            repo_key,
            pass_clock() - repo_lane_start,
        )

    def _collect_finished_lanes(timeout: float | None) -> bool:
        """Wait up to ``timeout`` for at least one outstanding lane to finish,
        then harvest every finished one. Returns False if none finished."""
        done, _not_done = wait(list(outstanding), timeout=timeout, return_when=FIRST_COMPLETED)
        for future in done:
            repo_key, entry, repo_root, repo_lane_start = outstanding.pop(future)
            _harvest_lane(future, repo_key, entry, repo_root, repo_lane_start)
        return bool(done)

    def _record_lane_overruns() -> None:
        """Final-drain deadline expired: report every lane still running.

        The lane is left running (its supervisor lock stays held, so the
        lock-held skip keeps the next pass out of that repo) and is recorded
        as deadline-partial, never as observed.
        """
        for future, (repo_key, _entry, _root, repo_lane_start) in outstanding.items():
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
        for repo_key, entry in selected:
            if _deadline_exceeded():
                # Issue #1832: stop starting new repo lanes once the pass is
                # over its cooperative budget. The remaining repos are
                # deferred (not failed) -- they sort first next pass via the
                # last_seen rotation below instead of never getting a turn
                # behind a slow repo.
                deferred_repo_keys.append(repo_key)
                continue

            # Issue #1832 under #1934: never let more than lane_concurrency
            # lanes stay outstanding. Without this throttle the submission
            # loop outruns the pool -- prep is fast, so every selected repo
            # is submitted before the check above can trip, and lanes queued
            # beyond the pool's width then run to completion past
            # max_pass_runtime_seconds on the executor's unconditional
            # shutdown join. Resolving the oldest outstanding lane first
            # reproduces the serial loop's bound: a repo whose turn arrives
            # after the deadline is deferred before its prep ever runs
            # (re-check below), while lanes already in flight finish
            # cooperatively.
            waited_for_slot = False
            while len(outstanding) >= lane_concurrency:
                waited_for_slot = True
                if not _collect_finished_lanes(_wait_budget()):
                    # Issue #2142: no lane finished inside the pass budget.
                    # Stop waiting; the repo is deferred below and the
                    # still-running lanes are reported by the final drain.
                    break
            if len(outstanding) >= lane_concurrency:
                deferred_repo_keys.append(repo_key)
                continue
            # The wait for a pool slot can consume the rest of the budget, so
            # re-check before prep -- but only when a wait actually happened:
            # the top-of-loop check is otherwise still fresh, and an
            # unconditional re-read would break callers (tests) that budget
            # one pass_clock read per repo.
            if waited_for_slot and _deadline_exceeded():
                deferred_repo_keys.append(repo_key)
                continue

            repo_lane_start = pass_clock()
            # Issue #3348: an entry with no recorded repo_root (absent, null or
            # blank) is stale too -- Path("") resolves to the process cwd, which
            # always passes is_dir(), so a missing root must be detected before
            # the path check, never defaulted into a lane against the cwd.
            repo_root_str = entry.get("repo_root")
            repo_root = Path(repo_root_str or "")
            if not repo_root_str or not repo_root.is_dir():
                # Issue #1372: a registry entry whose repo_root no longer exists is
                # STALE, not a live failing lane. Emit ONE warning-level
                # fleet_registry_stale_entry event into the DAEMON's own events.db
                # (fleet_state_path), never into the dead entry's recorded
                # state_dir — _record_lane_failure_event resolves the event state
                # path from the registry's recorded state_dir, and log_event
                # auto-mkdirs (#746), which resurrects a zombie directory under
                # %TEMP% on every pass. Skip the lane without making the pass fail
                # (ok=True, pass_skipped=True) so one corpse cannot degrade
                # fleet-wide tooling. The entry is collected for prune-after-grace.
                if repo_root_str:
                    stale_message = f"repo_root missing, stale entry skipped: {repo_root}"
                    stale_reason = "repo_root_missing"
                    stale_repo_root = str(repo_root)
                else:
                    stale_message = f"repo_root not recorded, stale entry skipped: {repo_key}"
                    stale_reason = "repo_root_unrecorded"
                    stale_repo_root = ""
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
                logger.info(
                    "fleet pass lane elapsed: lane=%s elapsed_seconds=%.1f",
                    repo_key,
                    pass_clock() - repo_lane_start,
                )
                continue

            touched_repo_keys.append(repo_key)
            lane_submitted = False
            try:
                # Load per-repo config through the global fleet layer so a fleet-wide
                # default (e.g. fleet.global_max_concurrent_sessions, watchdog knobs)
                # set once in <fleet_dir>/config.yaml applies here too; the per-repo
                # orchestrator.config.yaml still wins on any overlapping key.
                config = load_layered_config(
                    repo_root,
                    entry_config_path(repo_root, entry),
                    fleet_dir_override=fleet_dir_override,
                )
                # Cache the raw layered config for the api-worker fleet report
                # (captured before the notify-silencing replace below).
                loaded_configs[repo_key] = config
                # Fleet mode is the single notification authority: the aggregate
                # digest below emits once for the whole pass. Silence per-repo
                # dispatch()/loop() emission so one health transition doesn't fire
                # both a per-repo and a fleet-level notification.
                config = replace(config, notify=replace(config.notify, enabled=False))
                if drain:
                    config = apply_fleet_drain_config(config)
                paths = runtime_paths(repo_root, config.runtime.state_dir)

                # Issue #2754: a retired repo with live work runs wind-down
                # only; once quiescent it is skipped with no lane or event.
                if retired_pass_disposition(
                    repo_key, repo_root, config, paths.root, retired_by_key
                ):
                    retired_quiescent_keys.append(repo_key)
                    continue

                # Non-blocking supervisor lock: fleet passes must be mutually exclusive
                # with a supervised bash-rats loop on the same repo to avoid double-
                # dispatching through the governor's read-then-launch window.
                lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(paths.root))
                if lock is None:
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
                    continue

                try:
                    gh = github_client_for(repo_root, config, github=GitHub, dry_run=dry_run)
                    app = OrchestratorApp(
                        repo_root,
                        paths,
                        config,
                        gh,
                        dry_run=dry_run,
                        fleet_dir_override=fleet_dir_override,
                        ignore_pause=ignore_pause,
                    )
                    repo = typed_registry.get(repo_key)
                    if repo is None:
                        raise LookupError(repo_key)
                    lane = Lane.adopt(
                        repo,
                        app,
                        gh,
                        config,
                        policy=policy,
                        fleet_state_path=fleet_state_path,
                        lock=lock,
                        retired=retired_by_key.get(repo_key, False),
                        raw_config=loaded_configs[repo_key],
                    )
                    future = lane_pool.submit(
                        _run_fleet_repo_lane,
                        lane,
                        work_only=work_only,
                        limit=limit,
                        merge=merge,
                        ensure_labels=ensure_labels,
                        # Issue #1948: thread the pass deadline into the lane.
                        deadline_exceeded=_deadline_exceeded,
                    )
                except BaseException:
                    lock.release()
                    raise
                outstanding[future] = (repo_key, entry, repo_root, repo_lane_start)
                lane_submitted = True

            except Exception as exc:
                _record_repo_lane_error(repo_key, repo_root, entry, exc)
            finally:
                # Issue #1832: logged on every path that actually attempted this
                # repo's lane on this thread -- the non-fatal construction
                # failure branch and the supervisor-lock-held skip (its
                # `continue` still runs this `finally`). A submitted lane logs
                # its own elapsed line at collection time below, since it is
                # still running here. Not logged for a stale entry or a
                # deadline-deferred repo -- those never started a lane and
                # have their own (or no) elapsed line.
                if not lane_submitted:
                    logger.info(
                        "fleet pass lane elapsed: lane=%s elapsed_seconds=%.1f",
                        repo_key,
                        pass_clock() - repo_lane_start,
                    )

        # Final drain (issue #2142): harvest lanes as they finish, bounded by
        # the remaining pass budget. A lane still running at expiry is
        # reported by _record_lane_overruns and left running -- the pool is
        # shut down with wait=False below instead of joined.
        budget = _wait_budget()
        drain_deadline = None if budget is None else time.monotonic() + budget
        while outstanding:
            timeout = None if drain_deadline is None else drain_deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                break
            _collect_finished_lanes(timeout)
        _record_lane_overruns()
    finally:
        # No cancel_futures: a submitted-but-never-started future cancelled here
        # would skip the lane body's `finally: lock.release()` and strand the
        # phase-1 supervisor lock for the process lifetime.
        lane_pool.shutdown(wait=False)

    # Results were recorded from two interleaved sources -- skips/prep errors
    # during submission and lane completions during collection -- so restore
    # strict selection order (the serial loop's insertion order) before the
    # per-repo instrumentation and result consumers below.
    _selected_order = {key: i for i, (key, _entry) in enumerate(selected)}
    per_repo_results = dict(
        sorted(per_repo_results.items(), key=lambda kv: _selected_order[kv[0]])
    )

    # Issue #1372: prune stale registry entries past their grace period. The
    # grace_days knob is read from the global config's runtime section (the
    # fleet-wide layer); 0 disables pruning. The prune happens under
    # state_lock and is atomic (save_state uses temp-file + replace()).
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

    # Issue #1832: bump last_seen for every repo actually attempted this pass
    # so oldest-last_seen-first ordering rotates instead of staying static --
    # a deferred repo's last_seen is left untouched, so it sorts first next
    # pass (see _touch_registry_last_seen).
    _touch_registry_last_seen(fleet_json_path, touched_repo_keys, now, retired_by_key)

    # Issue #1832: the pass hit its cooperative deadline and pushed work to
    # the next pass instead of running unboundedly until an external watchdog
    # kills the whole supervisor. One summary event per pass (not one per
    # deferred item) keeps volume low; the deferred repo keys themselves are
    # also in the returned CommandResult's ``deferred`` field.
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
                    # Issue #1948: lanes the deadline cut short mid-pass --
                    # these ran (partially), unlike deferred_repo_keys.
                    "deadline_partial_repo_keys": deadline_partial_repo_keys,
                },
            )
        except Exception:
            logger.debug("Failed to record fleet_pass_deadline_deferred event")

    # Issue #1078: record per-repo lane liveness to the fleet-level events.db
    # so an operator can observe every repo's last lane completion from one
    # query, without hand-querying each repo's individual events.db. This
    # closes the diagnostic trap where the shared fleet log shows no lines for
    # a repo whose lane is merely late — silence in the shared log is no longer
    # indistinguishable from a broken fleet.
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

    # Call the notifier digest sink exactly once per fleet pass, via the real
    # #166 notify.py implementation (AttentionDigest + emit_digest).
    # ``notify_config`` is the sentinel-resolved binding from the pass top
    # (issue #1899), so the file sink lands rather than failing
    # "file_path is empty" under the documented default.
    digest: dict[str, Any] = {
        "events": attention_events,
        "count": len(attention_events),
        "orphan_sweep_calls": orphan_sweep_calls,
        "emitted": False,
    }
    # Build the digest whenever notify is on, then gate the *emission* on the
    # built digest's transitions (the inner ``if attention_digest.transitions``
    # added by #669). The previous outer ``and attention_events`` test was
    # redundant with that inner gate and tested a different, rawer signal — a
    # converged pass (every event routed to an explicit ``continue``, e.g. a
    # healthy ``runner_allocation``) has a non-empty ``attention_events`` list
    # but an empty ``transitions`` tuple, so the two tests disagreed on whether
    # to enter this block. #669's inner gate already prevented the
    # ``emit_digest(transitions=())`` empty-envelope call for that case; this
    # drop removes the contradictory outer condition rather than fixing a
    # currently-reproducing emission (issue #610). The ``notify_config`` check
    # stays outermost so no digest is built when notify is off.
    if notify_config is not None and getattr(notify_config, "enabled", False):
        health_state_file = _fleet_health_state_path(fleet_dir_override)
        # Issue #1755 (round-2 review): derive the registered-repo set from
        # the pass-start registry snapshot minus entries pruned this pass --
        # not a second, unlocked _load_registry re-read. Fail CLOSED:
        # _load_registry collapses a missing, corrupt, or empty fleet.json
        # into {"repos": {}}, so an empty registry is indistinguishable from
        # an unreadable one. Handing the filter frozenset() would delete
        # every repo-shaped baseline key; pass None instead, which disables
        # the membership GC outright (reconcile_fleet_health_baselines treats
        # an empty set identically, so the boundary is defended at both
        # layers).
        registry_repos = registry.get("repos")
        live_repo_keys = (
            frozenset(registry_repos) - frozenset(pruned_keys)
            if isinstance(registry_repos, dict)
            else frozenset()
        )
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

    # Build repos data with ok/message fields included for CLI rendering
    repos_data: dict[str, dict[str, Any]] = {}
    for k, r in per_repo_results.items():
        repo_data = dict(r.data)  # Copy to avoid mutation
        repo_data["ok"] = r.ok  # Add ok field for CLI rendering
        repo_data["message"] = r.message  # Surface per-repo failure message
        repos_data[k] = repo_data

    # api-worker fleet report line (issue #483): near read-only, never raises.
    # Reuse the configs already loaded this pass instead of re-loading every
    # repo config (review: redundant per-repo config reload each fleet pass).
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
    """Return True when a fleet pass produced actionable work.

    Activity is any dispatch, any successful merge, any generated review, or
    any attention event (stalled worker, error, health transition, skip).
    A skipped repo (another supervisor holds its lock) also counts as activity
    because the fleet is not idle.
    """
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
    """Aggregate of per-repo ``LocalSnapshot`` values for cheap fleet-wide delta detection.

    Each entry is keyed by the repo's name-with-owner so adding/removing a repo
    is also a delta.  The snapshots themselves include live session counts, so
    worker birth/death is detected even when sidecar file mtimes do not change.
    """

    repo_snapshots: frozenset[tuple[str, LocalSnapshot]]


def _repo_state_dirs(
    repo_root: Path,
    state_dir: Path,
    config: OrchestratorConfig | None = None,
) -> tuple[Path, Path, Path]:
    """Return the (sessions_dir, prs_dir, worktrees_dir) for a repo given its state dir.

    Honors ``devin.sessions_dir`` when a resolved config is provided, and
    takes the worktrees root from ``paths.worktree_roots`` (the same function
    ``paths.resolved_layout`` uses, so the host I/O volume is seen here too);
    without a config both fall back to the layout defaults.
    """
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


# Layered config per repo for the idle-poll snapshot (#3063). Parsing the YAML
# layers for every repo on every tick dominated an idle supervisor's CPU; the
# parse is a pure function of the layer files, so key it on their stat.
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
            # inode + ctime catch a replacement that preserves mtime and size
            # (cp -p, rsync -t, restore from backup, rename-over).
            sig.append((st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _snapshot_config(
    repo_root: Path, explicit: Path | None, fleet_dir_override: str | None
) -> OrchestratorConfig:
    """``load_layered_config``, re-parsed only when a layer file's mtime/size/inode/ctime changes.

    Failures are not cached, so a broken config is retried (and re-raised) each tick.
    """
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
    """Capture a cheap, network-free snapshot across all registered fleet repos."""
    registry = _typed_registry(fleet_dir_override)

    repo_snapshots: set[tuple[str, LocalSnapshot]] = set()
    for repo in registry.repos:
        retired = repo.read_retired()
        state_dir = repo.state_dir
        if state_dir is None or not state_dir.exists():
            continue
        recorded_root = repo.repo_root
        config: OrchestratorConfig | None = None
        # Issue #3348: no recorded root is a stale entry, never the cwd.
        if recorded_root is not None and recorded_root.is_dir():
            try:
                config = _snapshot_config(
                    recorded_root,
                    repo.config_path,
                    fleet_dir_override,
                )
            except Exception:  # noqa: BLE001 - match count_fleet_live_sessions containment
                config = None
        # With no recorded root, retired is False and config stays None, so
        # neither retired_repo_is_quiescent nor _repo_state_dirs reads this
        # placeholder.
        repo_root = recorded_root if recorded_root is not None else Path()
        # Issue #2754 drain rule: a retired repo leaves the snapshot only once
        # quiescent, so `fleet stop --drain` waits for its wind-down workers.
        if retired and retired_repo_is_quiescent(repo_root, config, state_dir):
            continue
        sessions_dir, prs_dir, worktrees_dir = _repo_state_dirs(repo_root, state_dir, config)
        repo_snapshots.add((repo.key, take_snapshot(sessions_dir, prs_dir, worktrees_dir)))

    return FleetLocalSnapshot(frozenset(repo_snapshots))


def _has_fleet_delta(
    before: FleetLocalSnapshot,
    after: FleetLocalSnapshot,
) -> bool:
    """Return True if any per-repo local signal changed between snapshots."""
    return before.repo_snapshots != after.repo_snapshots


def _fleet_has_configured_repos(
    fleet_dir_override: str | None, repos: tuple[str, ...] | None
) -> bool:
    """Return True when at least one repo is configured/selected for this scope.

    Gates the zero-repo-pass streak (issue #855 acceptance criterion 4): a
    fleet with zero registered repos -- or an explicit ``repos`` filter that
    matches none of them -- is a configuration state, not an incident, and
    must never move the streak counter. Reads the registry directly rather
    than deriving the answer from a completed ``fleet_loop`` call, because
    the #851 exit shape this alarm targets breaks out of the supervisor loop
    *before* ``fleet_loop`` is ever called.
    """
    # Issue #2754: retired repos do not count as configured fleet work.
    return any(
        not repo.read_retired() for repo in _typed_registry(fleet_dir_override).select(repos)
    )


# Exit reasons that mean "the code on disk changed underneath this process", so
# the supervisor must be replaced *now* rather than after a watchdog interval
# (#862). Every other reason is a deliberate stop and must not relaunch.
#
# This is a reason vocabulary rather than a `restart_requested` boolean set at
# the two restarting break sites, because the failure directions differ. A new
# break site that forgets to set a boolean reads as "normal exit" and silently
# reintroduces #862's downtime hole; one that forgets to set a reason reports
# "unknown", which is visible in the exit event and the launcher log. #855's
# zero-pass alarm also cannot currently tell these cases apart.
RESTART_EXIT_REASONS = frozenset({"self_deploy", "head_drift", BOOT_SYNC_EXIT_REASON})

# Exit reason for an honored ``fleet-pause.json`` flag (issue #1776). Not a
# restart reason: a paused supervisor must stay down.
FLEET_PAUSED_EXIT_REASON = "fleet_paused"

# Bound on the per-repo failure reasons appended to the pass-summary line
# (#893). ``message`` is operator-facing free text (e.g. "loop completed with
# N PR error(s)", a tracebacks-derived string from an unclassified exception
# path) with no length contract, so a single pathological message must not be
# able to make the summary line unbounded.
_PASS_SUMMARY_REASON_MAX_CHARS = 500


# Windows scheduled-task name that relaunches the fleet supervisor wrapper
# (scripts/fleet-pass.ps1 -> ``fleet supervise-loop``). The supervisor's
# restart-requesting exits (HEAD drift, self-deploy head-moved) rely on this
# task's 5-minute trigger to eventually relaunch a fresh wrapper after the
# in-process relaunch bound (supervise_loop) retires. Kept as a constant in
# lockstep with ``scripts/heartbeat_check.py``'s ``FLEET_TASK_NAME``: both
# refer to the same external Task Scheduler entry. There is no shared module
# because charlie_work must not import from scripts/ (and scripts/
# deliberately does not import charlie_work), so the two constants are
# synchronized by convention and by the matching name. A single external
# identifier is not the "manual list" kind of hardcoding the global rules
# warn against -- it has one value and one source of truth (the task XML).
_FLEET_WATCHDOG_TASK_NAME = "charlie-fleet-pass"

# Event kind recorded when a restart-requesting exit discovers the watchdog
# scheduled task is disabled (issue #604). Error level: a disabled watchdog
# turns a correct, well-reported restart exit into a silent indefinite fleet
# outage -- the exact condition the supervisor's own restart exit exists to
# prevent, now made visible somewhere other than the log.
_SUPERVISOR_RESTART_WATCHDOG_DISABLED = "supervisor_restart_watchdog_disabled"


@dataclass(frozen=True)
class WatchdogProbe:
    """Result of probing whether the fleet watchdog scheduled task is armed.

    ``armed`` is ``True`` when the task exists and is Enabled, ``False`` when
    it exists but is Disabled, and ``None`` when the probe could not
    determine either (non-Windows platform, ``schtasks`` missing, task not
    found, or unparseable output). ``detail`` carries a short
    human-readable status used in log lines and event payloads.
    """

    armed: bool | None
    detail: str


def probe_fleet_watchdog(
    *,
    task_name: str = _FLEET_WATCHDOG_TASK_NAME,
    run_command: Callable[..., RunResult] = run_captured,
    timeout_seconds: int = 15,
) -> WatchdogProbe:
    """Probe whether the fleet watchdog scheduled task is armed (Enabled).

    The supervisor's restart-requesting exits (HEAD drift, self-deploy
    head-moved) exit cleanly expecting a watchdog relaunch. This probe
    verifies the watchdog is actually armed before trusting that assumption:
    a disabled scheduled task turns a correct, well-reported restart exit
    into a silent indefinite fleet outage (issue #604: the 2026-07-25
    outage where ``charlie-fleet-pass`` was ``Enabled=false``, so a clean
    drift exit was followed by no relaunch at all).

    Windows-only by construction: ``schtasks`` does not exist on other
    platforms, so the probe returns ``armed=None`` there rather than
    blocking the exit or false-alarming. Never raises -- a probe failure
    degrades to ``armed=None`` (unknown), and callers only alert on a
    confirmed ``armed=False``.

    The "Scheduled Task State" field is parsed in preference to "Status":
    the latter reads ``Running``/``Ready``/``Disabled`` and conflates the
    task's enabled state with whether an instance is currently running,
    while "Scheduled Task State" is exactly the Enabled/Disabled flag the
    restart exit depends on.
    """
    if sys.platform == "darwin":
        # Spec C2: on the Mac the watchdog is a launchd job (see launchd_probe).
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
    """Surface a confirmed-disarmed watchdog on a restart-requesting exit.

    Called from every restart site (``self_deploy``, ``head_drift`` and
    ``boot_sync``) only when :func:`probe_fleet_watchdog` returned
    ``armed=False``. Alerts through two channels that are *not* the
    launcher log: the fleet attention digest (operator-facing, the same
    sink self-deploy failures use) and the fleet-level ``events.db``
    (queryable via ``query_events``). Best-effort and never raises -- an
    instrumentation failure must not break the exit path, mirroring
    ``record_supervisor_exit``.

    ``armed=None`` (unknown: non-Windows, schtasks missing, task not found)
    deliberately does NOT alert: it cannot prove the watchdog is disarmed,
    and alerting on every non-Windows restart would be a permanent false
    alarm. The gap it leaves (a missing task on Windows) is caught by
    ``scripts/heartbeat_check.py``'s ``check_runners`` on its own cadence.
    """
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
    """Record the resolved ``ci_fleet`` import location + sibling git state to events.db.

    Issue #954: the live supervisor imports ``ci_fleet`` from an editable
    working tree, not a commit. This is the "accept the coupling and
    instrument it" half -- it converts a silent hazard into an attributable
    one by stamping ``ci_fleet.__file__``, the sibling repo's HEAD, branch,
    and dirty-state into the fleet-level ``events.db`` at every supervisor
    start. Best-effort and never raises: a probe failure lands in the event
    payload's ``error`` field, and a ``log_event`` failure is swallowed by
    ``log_event`` itself.
    """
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
    """Run a continuous fleet supervisor loop.

    This is the fleet-wide equivalent of ``charlie bash-rats``/``run_supervised``:
    it polls cheap local signals (per-repo sidecar and verdict mtimes) across the
    registered fleet and calls ``fleet_loop`` only when something actionable
    changed or ``supervisor.full_pass_interval_seconds`` has elapsed since the
    last full pass. It sleeps for ``supervisor.poll_interval_seconds`` after an
    idle pass (or poll with no pass) and ``supervisor.active_cooldown_seconds``
    after an active pass. The loop continues until ``max_runtime_minutes``
    expires, ``max_passes`` is reached, or the operator interrupts it.

    A single ``fleet-supervisor.lock`` in the fleet directory prevents two
    ``charlie fleet supervise`` invocations from overlapping.
    """
    # Before anything else -- even config load: a repointed editable means the
    # code below this line is not the reviewed code. Positive violations refuse
    # startup; abstentions proceed with the reason logged (issue #974).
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

    # The fleet supervisor lock is taken before the pending-sync boot repair,
    # not merely before the loop: the repair may run a real ``uv sync``, and
    # a duplicate launch racing an incumbent mid-sync (its marker replaying,
    # zero live workers) would double-sync the same venv (issue #2312
    # round-2). Holding the lock through the heal makes "another supervisor
    # is alive" and "no concurrent sync" the same check.
    lock_path = layout.fleet_supervisor_lock_path(override=fleet_dir_override)
    lock = try_acquire_supervisor_lock(lock_path)
    if lock is None:
        return CommandResult(
            False,
            "fleet supervisor already running (fleet-supervisor.lock held)",
            # Reason carried here too so every exit route answers the same field.
            # Not a relaunch: another supervisor already holds the lock, so the
            # right move is to stand down, not to spawn a second one.
            {"exit_reason": "lock_held", "restart_requested": False},
        )

    # From here until the pass loop's own try/finally takes ownership of
    # the release (issue #627's supervisor_exited block), every exit path
    # -- a raise anywhere in startup, or the preflight refusal return --
    # must release the fleet supervisor lock itself, or a duplicate
    # launch would see "already running" for the life of this process.
    try:
        # Issue #2312: pending-sync boot repair, BEFORE the config load. A pre-fix
        # deferral (or crash survivor) can leave HEAD on the new tree while the
        # venv still holds the old commit's deps -- and the layered load below is
        # the first thing that crashes on that skew, so the repair cannot depend
        # on it. ``peek_runtime_state_dir`` reads only ``runtime.state_dir``
        # tolerantly from the same layer slots, and ``supervisor_runtime_paths``
        # resolves it exactly as the loaded config's state root will be. The
        # repair never raises, emits ``self_deploy_boot_sync`` when it fires, and
        # defers to live fleet workers on the same rule self_deploy uses. Skipped
        # under --dry-run for the same reason self_deploy previews instead of
        # pulling: a preview must not mutate the venv.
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
                # Issue #2919: the sync replaced packages this process already imported;
                # exit for a relaunch before loading config. Keyed on ``synced`` alone: a
                # failed, deferred or no-op repair changed nothing and must not restart.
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
            # Falling back to defaults silently is how a whole feature disappears
            # without a trace: every config-gated behavior (notify, labels, the
            # runner prologues) reverts to off while passes keep reporting success.
            # A typo in the global layer must be loud.
            logger.warning(
                "Fleet supervisor could not load the global config layer; "
                "continuing with per-repo config only (fleet-wide knobs fall back "
                "to per-repo values or defaults): %s",
                exc,
            )
            print(f"config load failed, continuing on per-repo config: {exc}", flush=True)

        # The global layer is required, but the per-repo config is still valid and
        # must not be discarded with it (#623); only a failing per-repo load too
        # falls back to pristine defaults. A host-wide ConstructionError is the one
        # error that never degrades -- see load_fleet_global_config.
        global_config = load_fleet_global_config(
            load_layered_config,
            Path.cwd(),
            fleet_dir_override=fleet_dir_override,
            fallback=OrchestratorConfig(),
            report=_report_global_load_failure,
        )

        # Provenance of the layer every fleet-wide knob comes from, logged once per
        # supervisor start (not per pass -- this is startup, so it costs one stat).
        # The prologue already logs what runner_allocation *resolved to*; the fact
        # missing from #590 is whether the file that declares it was read at all.
        #
        # Deliberately one stat() rather than an exists() flag: exists() collapses a
        # missing file, an unready device and an unresolvable path into the same bare
        # False, and all of them take load_layered_config's silent-{} branch. A bare
        # exists=False here would reproduce the exact ambiguity this line exists to
        # remove. See describe_config_file for which errors are and are not hidden.
        global_config_path = layout.global_config_path(override=fleet_dir_override)
        logger.info(
            "Fleet supervisor global config: path=%s %s",
            global_config_path,
            describe_config_file(global_config_path),
        )

        # Issue #1899: resolve the notify.file_path "" sentinel against the
        # supervisor's own bookkeeping root (see _fleet_notify_config) before
        # anything consumes it -- the raw layered value is the "derive from
        # runtime.state_dir" sentinel, so without this the report below flags
        # the documented default as misconfigured and every fleet-level emit
        # fails "file_path is empty".
        notify_config = _fleet_notify_config(global_config)

        # Issue #1859: publish the resolved notify sink once per supervisor
        # start, next to the global-layer provenance line -- a lost ``notify:``
        # section otherwise degrades the whole pipeline to silence with no
        # error anywhere. The fleet-state path targets the same events.db the
        # heartbeat consumer reads, so the resolution (including the absolute
        # digest path this daemon anchored) is a consumed signal, not a
        # write-only log line.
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
        # Fleet-only knobs live on the fleet-scoped section (issue #1978). The
        # getattr fallback tolerates a config object built by code that predates
        # the section (the same stand-in shape ``_run_fleet_allocation_prologue``
        # already tolerates), resolving to the dataclass defaults.
        fleet_cfg = getattr(global_config, "fleet_supervisor", None)
        if fleet_cfg is None:
            fleet_cfg = FleetSupervisorConfig()
        # Issue #3122 (ADR-0010): the foreman pass cadence config — a
        # host-side config lookup, not a ``charlie_work.foreman`` edge
        # (foreman_pass_spawn owns the read).
        foreman_pass_enabled, foreman_pass_interval = _foreman_pass_cadence(
            global_config, dry_run=dry_run
        )
        # The supervisor's private self-bookkeeping root is resolved via the
        # dedicated helper, which binds the phantom-state-dir opt-out (#1754).
        state_root = supervisor_runtime_paths(global_config.runtime.state_dir).root

        # Issue #1363: supervisor-startup preflight. Runs once, before the loop
        # starts -- a fatal host precondition (disk_floor, venv_identity)
        # means this process should never become the supervisor of record, not
        # loop and fail midway. Unlike the per-pass gate in
        # `OrchestratorApp._loop_impl` (which returns a refusal CommandResult for
        # the caller to interpret), a fatal failure HERE must end the process with
        # a distinct nonzero exit code the wrapper can recognize: PR #862's
        # EXIT_RESTART_REQUESTED (3) means "replace me, new code is on disk" --
        # reusing it for a refusal would tell a fresh wrapper to relaunch the very
        # process that just refused to start, in a tight loop. Reusing plain exit
        # 1 would fold this into "ordinary crash", losing the named condition an
        # operator should see at a glance in the fleet pass log. So this is its
        # own value, PREFLIGHT_REFUSAL_EXIT_CODE (4); the wrapper's relaunch logic
        # needs no special case for it because anything other than
        # EXIT_RESTART_REQUESTED already means "do not relaunch" (see
        # `supervise_loop.run_supervise_relaunch_loop` and its dedicated test).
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
        # Issue #1339: the LabelConfig-derived label ensure runs once per supervisor
        # startup per repo (on the first fleet_loop pass only), so a new
        # LabelConfig field converges to its label with no operator action. Cleared
        # to False after the first pass reaches fleet_loop regardless of outcome,
        # so a self-deploy / head-drift restart on pass 1 still re-ensures on the
        # next supervisor startup (a new process resets this local).
        labels_ensure_pending = True
        # Issue #738: split the aggregate "failed" count into genuine lane crashes
        # (errored) vs non-fatal ok=False conditions (with conditions) so the
        # final supervisor summary does not paint the majority of passes red the
        # way the per-pass headline used to. ``total_failed_repos`` is kept as the
        # sum of the two for backwards-compatible return-data consumers.
        total_errored_repos = 0
        total_conditions_repos = 0
        start_time = clock()
        # Set at every route out of the loop below; see RESTART_EXIT_REASONS.
        exit_reason: str | None = None
        # Issue #1716: operator stop/drain control plane (fleet_stop.FleetStopState).
        drain_state = FleetStopState()
        full_pass_interval = cfg.full_pass_interval_seconds
        last_full_pass_at = start_time - full_pass_interval
        # The periodic foreman pass child (issue #3122): spawned as
        # ``charlie scheme`` argv, polled for liveness, never waited on.
        # Anchored like ``last_full_pass_at`` so the first interval ticks
        # immediately on supervisor start.
        foreman_child: Any | None = None
        last_foreman_pass_at = start_time - foreman_pass_interval
        snapshot = _take_fleet_snapshot(fleet_dir_override=fleet_dir_override)

        # Supervisor lifecycle instrumentation (issue #627): record started/exited
        # events to the fleet-level events.db and maintain a heartbeat sidecar so
        # a killed supervisor (TerminateProcess, exit=-1) leaves a diagnosable gap
        # instead of only a launcher text marker. Acquiring the lock proves any
        # prior supervisor is gone, so a stale heartbeat with no ``exited_at`` here
        # means the prior one was killed — emit a retroactive supervisor_exited and
        # alert on it before this supervisor records its own start.
        # ``notify_config`` is the sentinel-resolved binding from startup
        # (issue #1899), shared by every _emit_fleet_transition site below.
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

        # Issue #1832: detect a supervisor stuck relaunching into repeated
        # wedge-kills with no completed pass recovering in between -- the
        # wedge-kill backstop (issue #728) is itself looping instead of the
        # relaunch converging on a healthy supervisor. Checked once at startup,
        # same as the abnormal-exit detection above, since each wedge-kill is
        # exactly what produces a fresh supervisor start here.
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

        # Record where ci_fleet was actually imported from plus the sibling
        # repo's HEAD and dirty-state (issue #954). The venv anchor check above
        # refuses a repointed install, but neither it nor declared_ci_fleet_root
        # records what the running process *actually loaded* -- and the editable
        # .pth means that is whatever is saved in the sibling working tree,
        # committed or not. This does not prevent anything; it makes the coupling
        # attributable when something breaks. Best-effort: a probe failure is
        # recorded in the event payload, never propagated to the supervisor path.
        _record_ci_fleet_provenance(supervisor_heartbeat_path(fleet_dir_override))

        # Exit tracking: ``_exit_code`` is 0 for every in-control clean exit (drain,
        # max_runtime, max_passes, HEAD-drift restart, self-deploy restart,
        # KeyboardInterrupt) and 1 for an uncaught exception. ``_exit_reason`` names
        # the branch. Both are consumed by the ``finally`` below to emit
        # ``supervisor_exited``. A TerminateProcess kill skips ``finally`` entirely,
        # leaving the heartbeat's ``exited_at`` null for the next start to detect.
        _exit_code = 0
        _exit_reason = "completed"

        # Capture the HEAD SHA at process startup so we can detect drift caused
        # by an external actor (operator pull, another process) between passes.
        # self_deploy only reports from_sha/to_sha for pulls *it* performed; a
        # HEAD moved out-of-band shows as "already up to date" and the daemon
        # silently runs stale code forever (observed 2026-07-23: ~90 minutes of
        # ConfigError crashes after an operator pulled origin/main manually while
        # the daemon was already running).
        startup_head = read_head_sha(orchestrator_root())

        # Issue #1934: the dead-review-claim sweep set used to run only inside
        # each repo's lane (dispatch_reviews) and via the standalone
        # ``reap-reviews`` command, so a dead claim waited a full fleet-wide
        # round (~55-67 min observed) to be freed. The supervisor now runs the
        # same sweep set once per selected repo on its own cadence from a
        # dedicated daemon thread, independent of -- and concurrent with -- the
        # lane pool and this pass scheduler. The sweeps never launch reviewers
        # and are state_lock-serialized / merge-on-write safe against a live
        # lane (issue #1874), so they neither need nor take the supervisor lock.
        # ``reap_sweep_interval_seconds`` <= 0 disables the scheduler.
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
            # Refresh the heartbeat at the top of every iteration so the
            # freshness signal stays at most one ``max_pass_runtime_seconds``
            # (plus the post-pass sleep) old on a live supervisor (issue #627).
            # A killed supervisor stops updating it, which is exactly the gap
            # the heartbeat check detects.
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

            # Issue #1716: operator stop/drain marker, polled between passes.
            stop_reason = drain_state.poll_stop_marker(fleet_dir_override)
            if stop_reason is not None:
                exit_reason = _exit_reason = stop_reason
                break

            # Issue #1776: persistent pause flag, read fresh each iteration and
            # only here -- between passes, never mid-pass. Nothing is killed;
            # the flag stays until `fleet resume`.
            if fleet_pause_pending(fleet_dir_override):
                print(
                    f"[{datetime.datetime.now().strftime('%H:%M:%S')}] fleet paused "
                    f"({layout.FLEET_PAUSE_FILENAME} present); exiting (live workers untouched)",
                    flush=True,
                )
                exit_reason = _exit_reason = FLEET_PAUSED_EXIT_REASON
                _exit_code = EXIT_FLEET_PAUSED
                break

            # Issue #3122 (ADR-0010): the periodic foreman pass. Spawned by
            # argv on every iteration, idle polls included — a slow Decide
            # can never delay a fleet pass (see foreman_pass_spawn).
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

            # Self-deploy before running the pass: FF-pull origin/main and sync
            # dependencies when pyproject.toml/uv.lock changed.  Non-fatal on a
            # diverged or dirty tree.
            # Issue #1716: skipped while draining — a head-moved restart exit
            # here would split the drain across watchdog ticks for no benefit
            # (the wrapper refuses to relaunch under a pending stop marker).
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
                # Real (non-previewed) success. Console output is unchanged from
                # before this fix -- print only on the previously-notable
                # outcomes -- but the notify digest gets a health-OK entry
                # unconditionally, on *every* real success, not only when the
                # venv was repaired. This is the single-point fix for issue
                # #817: _filter_fleet_health_transitions is a correct
                # recovery-edge detector, but it can only detect a recovery if
                # *some* entry carries a non-ERROR health value -- before this
                # fix only the venv_repaired branch ever produced one, so a
                # plain successful deploy fed the baseline nothing and the
                # first failure latched "self-deploy:-1" at ERROR forever
                # (34/34 tracked keys were latched this way).
                if deploy.synced or deploy.venv_repaired:
                    print(f"[{now_str}] self-deploy: {deploy.message}", flush=True)
                # Issue #1855: a pending sync starved past
                # ``dependency_sync_starvation_seconds`` takes the drain
                # posture below -- fleet_loop launches nothing new while the
                # reap/review/merge lanes keep running -- so live workers can
                # finish and the deferred ``uv sync`` can finally land.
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

            # A successful pull that actually moved HEAD updated the files on
            # disk, but this process already imported every charlie_work
            # module at startup -- Python does not hot-reload modules just
            # because git changed them underneath it. Left running, the
            # supervisor would keep executing whatever code was live at
            # process start for its entire (max-runtime-0 == unbounded)
            # lifetime, silently ignoring every fix merged to main afterward
            # (observed 2026-07-22: ~40 minutes on stale code, including a
            # dispatch-rework redispatch-cap fix and a worker model-pin fix
            # that had already landed on main). Exit cleanly here so the
            # scheduled-task watchdog (5-minute trigger, MultipleInstancesPolicy
            # =IgnoreNew) relaunches a fresh process with the new commit
            # actually imported. Safe to do before this pass's fleet_loop
            # call: no dispatch/state mutation has happened yet this
            # iteration, and state.json is disk-persisted, not in-memory, so
            # the next process resumes from exactly where this one left off.
            # Bind the shas to locals so the non-None guard survives into the
            # message below; folding the check into a bool() loses it.
            #
            # A deferred ``uv sync`` that finally lands is the same hazard one
            # layer down: HEAD moved on an earlier pass (that pass restarted),
            # so this pass's ``head_changed`` is False, yet the sync just
            # replaced third-party packages on disk that this process already
            # imported. Without a restart here a dependency bump stays
            # unloaded until some unrelated commit restarts the daemon
            # (observed 2026-10-01: the sync installed ci-fleet 0.4.0 at
            # 21:46 PDT and the running supervisor kept executing 0.3.0).
            # ``synced`` is True only when ``uv sync`` actually ran and
            # succeeded, which clears the pending-sync marker, so the next
            # pass reports synced=False and this cannot loop.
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
                # Issue #604: this exit assumes the watchdog scheduled task is
                # armed and will relaunch the fleet. Verify it before trusting
                # that -- a disabled task turns this clean restart exit into a
                # silent indefinite outage. Alert (not just log) when it is not.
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

            # Independent drift check: even when self_deploy reports "already
            # up to date" (head_changed=False), HEAD may have been moved by an
            # external actor (operator pull, another process) since this
            # process started. Python does not hot-reload modules on disk
            # changes, so we must exit and let the watchdog relaunch with the
            # new code (observed 2026-07-23: ~90 minutes of ConfigError crashes
            # after an operator pulled origin/main while the daemon was
            # already running — self_deploy saw "already up to date" every
            # pass because HEAD was already at the new commit).
            # Issue #1716: skipped while draining — same reasoning as the
            # self-deploy skip above.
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
                # Issue #604: same watchdog-armed verification as the
                # self-deploy restart site above. The drift exit is the one
                # that bit on 2026-07-25: the task was ``Enabled=false``, so
                # this clean, well-reported exit was followed by no relaunch
                # at all. Alert through a non-log channel when the watchdog
                # the exit depends on is not armed.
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

            if not drain_state.draining:  # docs/specs/main-sync.md; never raises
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
                # Issue #1339: ensure LabelConfig-derived labels exist on each
                # repo on the first pass only (once per supervisor startup).
                ensure_labels=labels_ensure_pending,
                # Issue #1716: a drain pass still runs reap/verdict/review/
                # merge lanes but dispatches nothing new.
                # Issue #1855: same posture while a pending sync is starved --
                # derived per-pass from the marker's age (not latched), so it
                # lifts automatically the pass the sync finally lands.
                drain=drain_state.draining or (deploy is not None and deploy.starved),
                # Issue #1832: cooperative in-pass deadline, enforced from the
                # same FleetSupervisorConfig field the external wedge-kill
                # watchdog's stale bound derives from (3x this), and the same
                # injectable monotonic clock already used for this loop's own
                # max_runtime check -- so a deadline test can control both
                # without a real sleep.
                deadline_seconds=fleet_cfg.max_pass_runtime_seconds,
                pass_clock=clock,
            )
            labels_ensure_pending = False
            # Issue #1832: the wedge-loop detector's reset signal -- this pass
            # returned at all (success, business failure, or a deadline-
            # deferred partial all count), so it was not wedged.
            record_fleet_pass_completed(
                fleet_dir_override,
                pass_number=pass_number,
                outcome="ok" if pass_result.ok else "failed",
            )

            data = pass_result.data
            repos_data = data.get("repos", {}) if isinstance(data, dict) else {}
            digest = data.get("digest", {}) if isinstance(data, dict) else {}
            repo_count = len(repos_data)
            # Issue #738: split "failed" into "errored" (a genuine lane crash,
            # the exception path in fleet_loop that sets ``errored: True`` on
            # the result data) and "with conditions" (app.loop() returned
            # ok=False for a non-fatal business condition -- PR errors, the
            # unauthorized-merge tripwire, repo_root missing, etc.). The old
            # single "failed" count was red on 57% of passes and gated nothing.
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

            # Issue #738: emit a per-repo WARNING for every non-ok repo so the
            # reason is recoverable from the supervisor log (fleet-pass.log)
            # after the fact, not just from the deduped/truncated summary
            # suffix below. The exception path already logs via
            # logger.exception inside fleet_loop; this covers the non-fatal
            # ok=False conditions from app.loop() that were previously silent
            # in the log entirely.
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
            # #893: the per-repo failure reason (e.g. a known, acked-releasable
            # control like the unauthorized-merge tripwire) is already sitting
            # in repos_data[key]["message"] (set by fleet_loop) but was never
            # read here. Append it, on the existing line (an attribute of the
            # pass, not a separate report -- see the api_worker_report line
            # below for the precedent on when a *second* line is warranted
            # instead). The per-repo WARNING above (#738) is the durable,
            # untruncated record; this suffix is the at-a-glance digest.
            if failed:
                # Strip before filtering, not after: a whitespace-only message
                # is falsy-after-strip but truthy-before, so filtering on the
                # raw value would let an empty-looking reason through as "[]".
                raw_reasons = (
                    str(r.get("message") or "").strip()
                    for r in repos_data.values()
                    if isinstance(r, dict) and not r.get("ok", True)
                )
                reasons = sorted({m for m in raw_reasons if m})
                if reasons:
                    reason_text = "; ".join(reasons)
                    if len(reason_text) > _PASS_SUMMARY_REASON_MAX_CHARS:
                        # Plain ASCII ellipsis, not U+2026: this print() runs
                        # through whatever locale-derived stdout encoding the
                        # supervisor's launch chain picked (wscript -> ps ->
                        # cmd -> uv), and a codepage without U+2026 (cp437,
                        # cp850) would turn a truncation marker into a
                        # UnicodeEncodeError that crashes the whole pass.
                        reason_text = reason_text[: _PASS_SUMMARY_REASON_MAX_CHARS - 3] + "..."
                    summary += f" [{reason_text}]"

            print(summary, flush=True)

            # api-worker fleet report line (issue #483): one line per pass
            # when any repo configures the section, keeping partial rollout
            # visible until fleet-wide enablement completes.
            api_worker_report = data.get("api_worker_report") if isinstance(data, dict) else None
            if isinstance(api_worker_report, dict) and api_worker_report.get("line"):
                print(f"[{now_str}] {api_worker_report['line']}", flush=True)

            # Snapshot after the pass becomes the baseline for the next delta
            # check; this avoids a spurious extra pass when this pass's own
            # side-effect writes (new session sidecars, verdict files, etc.)
            # show up as a "delta" on the very next poll.
            snapshot = _take_fleet_snapshot(fleet_dir_override=fleet_dir_override)

            # Issue #1716: drain completion is checked post-pass too — the
            # due pass above adopted the last worker's outcome.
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

        # Issue #855 (the general shape behind #851): a cycle can complete
        # with exit code 0 having done zero repo passes -- e.g. every restart
        # exits via the self-deploy HEAD-moved break above before ever
        # reaching fleet_loop -- and every existing health signal reads
        # green because, by its own accounting, nothing failed. Record this
        # process's aggregate total_repo_passes (already computed and
        # printed in the summary below) against the persisted streak so N
        # consecutive such cycles escalate instead of repeating silently.
        # Placed inside the try block, after the loop, so a bookkeeping
        # failure here is caught by the except Exception handler below
        # instead of propagating out of run_fleet_supervise uncaught.
        # Deliberately skipped on KeyboardInterrupt (falls through the
        # except clause below without reaching this line): an
        # operator-initiated stop is not the automatic-failure pattern this
        # alarm targets.
        # Contained locally rather than left to the handler below. This call does
        # real file I/O (mkdir, state_lock, log_event) and its own docstring says
        # it can raise. If it did, the handler's `aborted` reason replaced an
        # already-set `self_deploy`/`head_drift`, restart_requested went False,
        # and the wrapper did NOT relaunch -- reintroducing #862 through a
        # secondary bookkeeping failure. A zero-pass counter that failed to
        # record is worth a log line; it is not worth suppressing a restart.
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
        # An operator stop must never relaunch. Named rather than left unset so
        # the exit event distinguishes it from a break site that forgot a reason.
        exit_reason = "interrupted"
    except Exception as exc:
        _exit_code = 1
        _exit_reason = "exception"
        elapsed_s = clock() - start_time
        # Defence in depth behind the contained streak call above: if any future
        # post-break statement raises, an already-set restarting reason must
        # survive. Overwriting it with "aborted" is what made a bookkeeping
        # failure able to cancel a self-deploy relaunch.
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
            # Stop the out-of-band reap scheduler before releasing the
            # supervisor lock (issue #1934). ``set`` wakes the loop's
            # ``Event.wait`` sleep immediately; the bounded join keeps a
            # slow in-flight sweep from stalling exit indefinitely.
            reap_thread, reap_stop_event = reap_scheduler
            reap_stop_event.set()
            reap_thread.join(timeout=10)
        lock.release()
        # Record supervisor_exited for every in-control exit (issue #627). A
        # TerminateProcess kill never reaches here — that is the gap the next
        # start's detect_prior_abnormal_exit recovers. Best-effort: wrapped so
        # an instrumentation failure cannot break the exit path.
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
    """Best-effort fleet-level record that the relaunch bound refused a restart.

    The whole point of the cap is to exit cleanly so the scheduled task's tick
    regains restart authority, and a failure to *record* that must not turn the
    clean exit into a crash.
    """
    try:
        state_path = layout.state_file_path(layout.default_state_root(orchestrator_root()))
        log_event(
            state_path,
            "supervise_relaunch_cap_reached",
            {
                "launches": result.launches,
                "relaunches": result.relaunches,
                "last_exit_code": result.last_exit_code,
                # #903: which of the two cap conditions this was -- "retirement"
                # (healthy wrapper stepping aside after sustained uptime) or
                # "non_convergence" (every child died on startup). Without it a
                # reader cannot tell an expected event from an incident, and
                # this function's own contract above claims the event says
                # exactly which condition occurred.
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
    """Run one ``fleet supervise`` child to completion; return its exit code.

    ``Popen`` + ``wait`` with *inherited* stdio, deliberately not
    ``subprocess_runner.run_captured``: the child runs for hours and
    ``capture_output=True`` would buffer its entire log in memory. Inheriting
    also leaves the launcher's own ``>> $log`` redirection as the single place
    output lands, unchanged from before this wrapper existed.

    This is a wrapper waiting on its own child, so it is outside the adapter
    "never block on worker completion" invariant — blocking here is the point.

    ``sys.executable`` keeps the child in the venv the wrapper was started in;
    ``-m charlie_work`` rather than the console script because of #854 (the
    running ``charlie.exe`` is the file ``uv sync`` must delete on self-deploy).

    ``no_console_window_kwargs`` and *not* ``hidden_console_kwargs``, even though
    this is a long-lived worker-shaped spawn: ``CREATE_NEW_CONSOLE`` gives the
    child that console's std handles instead of the ones it inherits, which
    would silently redirect the supervisor's entire log away from the launcher's
    ``>> $log`` and into a hidden console nobody can read. ``CREATE_NO_WINDOW``
    suppresses the window while leaving inherited handles intact.

    ``wedge_watchdog_factory``: when not ``None``, called with the child
    ``Popen`` to obtain a :class:`~charlie_work.wedge_watchdog.WedgeWatchdog`
    (or ``None`` to skip). The watchdog runs as a daemon thread alongside
    ``process.wait()`` and kills the child if its heartbeat goes stale (issue
    #728). The factory is injectable so tests can disable it or supply a
    watchdog pointed at a test-controlled heartbeat path.
    """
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
        # The watchdog records its supervisor_wedged_killed event *after*
        # process.kill() succeeds — which is also the moment wait() returns
        # here. Without this bounded join the wrapper exits and tears down
        # the daemon thread mid-write, silently losing the forensic event
        # (144 kills / 0 recorded rows during the #1333 incident). The
        # timeout bounds a wedged event write so it cannot wedge the
        # wrapper. ``killed`` is set between kill() and the event write, so
        # a lost GIL-switch race here degrades to the old lost-event
        # behavior at worst — it never blocks a healthy exit.
        watchdog_thread.join(timeout=10.0)
    return exit_code


def _default_wedge_watchdog(process: subprocess.Popen[Any]) -> WedgeWatchdog:
    """Construct the production wedge watchdog for a spawned supervisor child.

    The heartbeat path resolves through ``supervisor_heartbeat_path(None)``,
    which follows the same ``fleet_dir()`` resolution (env override then
    platform default) the child uses when no ``--fleet-dir`` override is
    passed. In production the scheduled task launches ``supervise-loop`` with
    no ``--fleet-dir``, so wrapper and child resolve the same fleet directory.
    """
    return WedgeWatchdog(process, supervisor_heartbeat_path(None))


# Sentinel distinguishing "use the default watchdog factory" from
# "watchdog explicitly disabled (factory is None)". Without it, a ``None``
# default for ``wedge_watchdog_factory`` would be ambiguous between "on" and
# "off" — and the whole point is that the watchdog is ON by default in
# production.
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
    """Run ``fleet supervise``, relaunching immediately on a restart request.

    ``supervise_args`` is forwarded to the child verbatim rather than being
    re-declared flag by flag here: a per-flag list would silently stop
    forwarding any option added to ``fleet supervise`` later.

    ``on_cap_reached`` is injectable for the same reason ``spawn`` is. The
    default writes a real event to the real state file resolved from
    ``orchestrator_root()``, so a test exercising the cap path with defaults
    writes into the **live** ``events.db`` that the running supervisor owns --
    both polluting production data and contending for its state lock. Tests
    pass their own recorder and assert on it.

    ``wedge_watchdog_factory``: controls the wedge-detection watchdog (issue
    #728). Defaults to :func:`_default_wedge_watchdog` (ON). Pass a callable
    that returns ``None`` to disable, or a callable that returns a
    :class:`~charlie_work.wedge_watchdog.WedgeWatchdog` pointed at a
    test-controlled heartbeat path. Only consulted when ``spawn`` is also left
    at its default — an injected ``spawn`` owns its own process lifecycle and
    is responsible for its own watchdog (if any).

    ``fleet_dir_override`` scopes the operator stop-marker check (issue
    #1716): a pending ``fleet-stop-request.json`` outranks a child's
    restart request. Must match the fleet dir the child uses — production
    passes the resolved ``--fleet-dir``, tests a tmp path.
    """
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
        return supervise_loop_interrupted_result()  # issue #1716

    # A cap is a *clean handoff*, not a failure: the wrapper deliberately gives
    # restart authority back to the 5-minute trigger rather than spinning. So the
    # last exit being EXIT_RESTART_REQUESTED is ok, exactly like a plain 0.
    #
    # Reporting the cap as ok=False (exit 1) was the first draft, and it is wrong
    # for the same reason #862 itself is: it makes two different conditions
    # indistinguishable. `except Exception` in `run_fleet_supervise` also exits 1,
    # so an operator seeing LastTaskResult=1 could not tell "supervisor crashed"
    # from "self-deploy is not converging" — the ambiguity just moves up a layer
    # instead of being removed. The cap's signal is the distinct log line and the
    # `supervise_relaunch_cap_reached` event, both of which say exactly which
    # condition occurred; the exit code does not need to carry it too.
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
