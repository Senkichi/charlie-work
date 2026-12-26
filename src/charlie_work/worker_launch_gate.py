from __future__ import annotations

import logging
import os
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import charlie_work.model_tier as model_tier
from charlie_work import layout, role_selection
from charlie_work.adapters import (
    AdapterSettings,
    SessionDispatchResult,
    SessionRequest,
    manifest_adapter_label,
    write_session_results,
)
from charlie_work.atomic_write import write_json_atomic
from charlie_work.fleet_harness_caps import effective_harness_caps, has_live_cap
from charlie_work.fleet_lock_holder import fleet_lock_held_extra
from charlie_work.fleet_registry import try_acquire_fleet_lock
from charlie_work.harnesses import HARNESS_REGISTRY
from charlie_work.worker_launch_gates import (
    CLAMPED_BY_HARNESS_MAX,  # noqa: F401  (deliberate re-export)
    REASON_CONCURRENCY_CAP,  # noqa: F401  (deliberate re-export)
    REASON_FLEET_LOCK_HELD,
    REASON_FLEET_PAUSED,  # noqa: F401  (deliberate re-export)
    REASON_LAUNCH_LOCK_INVALID,
    REASON_PROVIDER_THROTTLED,
    WorkerLaunchDeferral,
    _apply_harness_caps,
    _harness_free_slots,
    lock_free_launch_gates,
)
from charlie_work.host.clock import Clock
from charlie_work.host.launch import worker_error_results

if TYPE_CHECKING:
    from charlie_work.workflow import OrchestratorApp


def _workflow() -> Any:
    import charlie_work.workflow as wf

    return wf


logger = logging.getLogger(__name__)

_MINT = object()

FleetLockAcquirer = Callable[[str | None], Any]

_LOCK_RETRY_MIN_SECONDS = 0.05
_LOCK_RETRY_MAX_SECONDS = 0.15


class FleetLaunchLock:
    __slots__ = (
        "_lock",
        "_released",
        "_token",
        "_acquire",
        "_fleet_dir_override",
        "_holder_repo",
        "_wrote_holder",
        "_clock",
        "_acquired_at",
        "_released_at",
        "_permit_issued_at",
        "_launch_started_at",
        "_launch_done_at",
    )

    def __init__(
        self,
        lock: Any,
        token: object,
        *,
        acquire: FleetLockAcquirer | None = None,
        fleet_dir_override: str | None = None,
        holder_repo: str | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._lock = lock
        self._released = False
        self._token = token
        self._acquire = acquire
        self._fleet_dir_override = fleet_dir_override
        self._holder_repo = holder_repo
        self._wrote_holder = False
        self._clock = clock
        self._acquired_at: float | None = None
        self._released_at: float | None = None
        self._permit_issued_at: float | None = None
        self._launch_started_at: float | None = None
        self._launch_done_at: float | None = None

    @property
    def valid(self) -> bool:
        return self._token is _MINT and not self._released

    def ensure_acquired(self, wait_seconds: float) -> float | None:
        if self._released:
            return None
        if self._acquire is None:
            return 0.0
        acquire = self._acquire
        start = time.monotonic()
        deadline = start + max(0.0, wait_seconds)
        lock = acquire(self._fleet_dir_override)
        while lock is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(
                min(remaining, random.uniform(_LOCK_RETRY_MIN_SECONDS, _LOCK_RETRY_MAX_SECONDS))
            )
            lock = acquire(self._fleet_dir_override)
        self._acquire = None
        if lock is None:
            self._released = True
            return None
        self._lock = lock
        if self._clock is not None:
            self._acquired_at = self._clock.monotonic()
        self._write_holder()
        return time.monotonic() - start

    def note_permit_issued(self) -> None:
        if self._clock is not None and self._acquired_at is not None:
            self._permit_issued_at = self._clock.monotonic()

    def note_launch_started(self) -> None:
        if (
            self._clock is not None
            and self._acquired_at is not None
            and self._launch_started_at is None
        ):
            self._launch_started_at = self._clock.monotonic()

    def note_launch_done(self) -> None:
        if self._clock is not None and self._acquired_at is not None:
            self._launch_done_at = self._clock.monotonic()

    def event_fields(self) -> dict[str, Any]:
        if self._acquired_at is None:
            if self._acquire is None:
                return {}
            return {"launch_lock_held_seconds": 0.0, "launch_lock_phase_seconds": {}}
        if self._clock is None:
            return {}
        end = self._released_at if self._released_at is not None else self._clock.monotonic()
        starts: list[tuple[str, float]] = [("governor", self._acquired_at)]
        if self._permit_issued_at is not None:
            starts.append(("selection", self._permit_issued_at))
        if self._launch_started_at is not None:
            starts.append(("launch", self._launch_started_at))
        if self._launch_done_at is not None:
            starts.append(("post_launch", self._launch_done_at))
        phases = {
            name: (starts[i + 1][1] if i + 1 < len(starts) else end) - start
            for i, (name, start) in enumerate(starts)
        }
        return {
            "launch_lock_held_seconds": end - self._acquired_at,
            "launch_lock_phase_seconds": phases,
        }

    def _write_holder(self) -> None:
        if self._holder_repo is None:
            return
        path = layout.fleet_lock_holder_path(override=self._fleet_dir_override)
        payload = {
            "repo": self._holder_repo,
            "pid": os.getpid(),
            "acquired_at": datetime.now(UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(path, payload)
        except OSError:
            return
        self._wrote_holder = True

    def _clear_holder(self) -> None:
        if not self._wrote_holder:
            return
        self._wrote_holder = False
        try:
            layout.fleet_lock_holder_path(override=self._fleet_dir_override).unlink()
        except OSError:
            pass

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._lock is None:
            return
        if self._acquired_at is not None and self._clock is not None:
            self._released_at = self._clock.monotonic()
        self._clear_holder()
        self._lock.release()

    def __enter__(self) -> FleetLaunchLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


@dataclass
class _LaunchLedger:
    launched: int = 0
    harness_free: dict[str, int] = field(default_factory=dict)
    host_free: int | None = None


@dataclass(frozen=True)
class WorkerLaunchPermit:
    requested: int
    max_launches: int
    governor: Any
    _launch_lock: FleetLaunchLock = field(repr=False, compare=False)
    _owns_lock: bool = field(default=False, repr=False, compare=False)
    _ledger: _LaunchLedger = field(default_factory=_LaunchLedger, repr=False, compare=False)
    _token: object = field(default=None, repr=False, compare=False)
    role_selection: Any = field(default=None, repr=False, compare=False)

    @property
    def clamped(self) -> bool:
        return self.max_launches < self.requested

    @property
    def remaining(self) -> int:
        return max(0, self.max_launches - self._ledger.launched)

    def release(self) -> None:
        if self._owns_lock:
            self._launch_lock.release()

    def __enter__(self) -> WorkerLaunchPermit:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def acquire_fleet_launch_lock(
    app: OrchestratorApp,
    *,
    acquire: FleetLockAcquirer = try_acquire_fleet_lock,
    cap: int | None = None,
) -> FleetLaunchLock:
    if cap is None:
        cap = app.config.fleet.global_max_concurrent_sessions
        if cap <= 0 and has_live_cap(effective_harness_caps(app.config)):
            cap = 1
    if cap <= 0:
        return FleetLaunchLock(None, _MINT)
    return FleetLaunchLock(
        None,
        _MINT,
        acquire=acquire,
        fleet_dir_override=app.fleet_dir_override,
        holder_repo=app.repo_root.name,
        clock=app.host.clock,
    )


def issue_worker_launch_permit(
    app: OrchestratorApp,
    requested: int,
    *,
    live_count: int | None = None,
    apply_open_pr_backpressure: bool = False,
    launch_lock: FleetLaunchLock | None = None,
    acquire: FleetLockAcquirer = try_acquire_fleet_lock,
    remote_budget: bool = False,
) -> WorkerLaunchPermit | WorkerLaunchDeferral:
    _wf = _workflow()

    selection, preflight = lock_free_launch_gates(app)
    if preflight is not None:
        return preflight
    assert selection is not None

    owns_lock = launch_lock is None
    if launch_lock is None:
        launch_lock = acquire_fleet_launch_lock(app, acquire=acquire)
    elif not (isinstance(launch_lock, FleetLaunchLock) and launch_lock.valid):
        return WorkerLaunchDeferral(REASON_LAUNCH_LOCK_INVALID)

    wait_seconds = app.config.fleet.launch_lock_wait_seconds
    waited = launch_lock.ensure_acquired(wait_seconds)
    if waited is None:
        return WorkerLaunchDeferral(
            REASON_FLEET_LOCK_HELD, ok=True, extra=fleet_lock_held_extra(app, wait_seconds)
        )

    try:
        if live_count is None:
            live_count = app.host.sessions.live_workers(
                app._layout.sessions_dir, app.paths.state_file
            )
        governor_kwargs: dict[str, Any] = {"live_count": live_count}
        if apply_open_pr_backpressure:
            governor_kwargs["apply_open_pr_backpressure"] = True
        gov = app._apply_concurrency_governor(requested, **governor_kwargs)
        selection, gov = _apply_harness_caps(app, selection, gov, remote_budget=remote_budget)

        with _wf.state_lock(app.paths.state_file):
            state = _wf.load_state(app.paths.state_file)
            throttled_until = state.get("throttled_until")
            throttled = _wf.is_throttled(state) and not role_selection.window_covered(
                throttled_until,
                selection,
                reason=state.get("throttle_reason"),
                adapter_kind=state.get("throttle_adapter_kind"),
                harness=state.get("throttle_harness"),
                model=state.get("throttle_model"),
            )
    except BaseException:
        if owns_lock:
            launch_lock.release()
        raise

    if throttled:
        if owns_lock:
            launch_lock.release()
        return WorkerLaunchDeferral(
            REASON_PROVIDER_THROTTLED, throttled_until=throttled_until, governor=gov
        )
    launch_lock.note_permit_issued()
    return WorkerLaunchPermit(
        requested=requested,
        max_launches=max(0, int(gov.dispatch_limit)),
        governor=gov,
        _launch_lock=launch_lock,
        _owns_lock=owns_lock,
        _ledger=_LaunchLedger(
            harness_free=_harness_free_slots(app, gov), host_free=gov.host_dispatch_limit
        ),
        _token=_MINT,
        role_selection=selection,
    )


def _refusal_reason(permit: object, count: int, settings: AdapterSettings) -> str | None:
    if not isinstance(permit, WorkerLaunchPermit) or permit._token is not _MINT:
        return "no valid worker launch permit (not issued by issue_worker_launch_permit)"
    if not permit._launch_lock.valid:
        return "worker launch permit's fleet lock is no longer held"
    if count > permit.remaining:
        return (
            f"{count} launch(es) requested but the permit allows "
            f"{permit.remaining} of {permit.max_launches}"
        )
    host_free = permit._ledger.host_free
    if host_free is not None and settings.role != "worker" and count > host_free:
        return f"{count} launch(es) as configured on this host, which has room for {host_free}"
    return None


def _tier_groups(
    app: OrchestratorApp,
    selection: Any,
    settings: AdapterSettings,
    requests: list[SessionRequest],
    ledger: _LaunchLedger | None = None,
) -> list[tuple[Any, str | None, list[SessionRequest]]]:
    harness_free = ledger.harness_free if ledger is not None else None
    prefix = app.config.labels.model_tier_prefix
    if selection is None or settings.role != "worker" or not prefix:
        return [(selection, None, list(requests))]
    default: list[SessionRequest] = []
    by_tier: dict[str, list[SessionRequest]] = {}
    for request in requests:
        tiers = model_tier.model_tiers(request.labels, prefix)
        if len(tiers) == 1:
            by_tier.setdefault(tiers[0], []).append(request)
            continue
        if tiers:
            model_tier.emit_tier_fallback(
                app.write_gate,
                tier=",".join(tiers),
                reason=model_tier.CONFLICTING,
                numbers=[request.issue_number],
            )
        default.append(request)
    served: list[tuple[Any, str | None, list[SessionRequest]]] = []
    for tier, members in sorted(by_tier.items()):
        tier_selection, reason = model_tier.select_for_config(selection.chain, tier, app.config)
        if tier_selection is None:
            model_tier.emit_tier_fallback(
                app.write_gate,
                tier=tier,
                reason=reason,
                numbers=[request.issue_number for request in members],
            )
            default.extend(members)
            continue
        harness = tier_selection.entry.harness
        own_harness = selection.entry is not None and selection.entry.harness == harness
        capped = harness_free is not None and harness in harness_free and not own_harness
        host_free = (
            None if HARNESS_REGISTRY[harness].remote or ledger is None else ledger.host_free
        )
        refused = None
        if capped and len(members) > harness_free[harness]:
            refused = model_tier.HARNESS_CAP
        elif host_free is not None and len(members) > host_free:
            refused = model_tier.HOST_CAP
        if refused is not None:
            model_tier.emit_tier_fallback(
                app.write_gate,
                tier=tier,
                reason=refused,
                numbers=[request.issue_number for request in members],
            )
            default.extend(members)
            continue
        if capped:
            harness_free[harness] -= len(members)
        if host_free is not None:
            ledger.host_free = host_free - len(members)
        served.append((tier_selection, tier, members))
    if default or not served:
        return [(selection, None, default), *served]
    return served


def _launch_workers(
    app: OrchestratorApp,
    permit: WorkerLaunchPermit,
    settings: AdapterSettings,
    requests: list[SessionRequest],
) -> list[SessionDispatchResult]:
    reason = _refusal_reason(permit, len(requests), settings)
    if reason is not None:
        logger.error("worker launch refused for %d request(s): %s", len(requests), reason)
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter=settings.adapter,
                ok=False,
                error=f"worker launch refused: {reason}",
            )
            for request in requests
        ]
    permit._ledger.launched += len(requests)
    permit._launch_lock.note_launch_started()
    _wf = _workflow()
    groups = _tier_groups(app, permit.role_selection, settings, requests, permit._ledger)
    results: list[SessionDispatchResult] = []
    adapters: set[str] = set()
    for selection, tier, group in groups:
        if results and group and settings.launch_stagger_seconds > 0 and not settings.dry_run:
            time.sleep(settings.launch_stagger_seconds)
        group_settings = settings
        if selection is not None and settings.role == "worker" and selection.is_fallback:
            group_settings = role_selection.worker_settings_for(app, selection)
        adapters.add(group_settings.adapter)
        try:
            group_results = app.host.worker_launch.launch(
                app.repo_root,
                app._layout.session_manifest,
                app._layout.session_results,
                group_settings,
                group,
            )
        except Exception as exc:
            group_results = worker_error_results(
                app.repo_root, group_settings, group, f"launch failed: {exc}"
            )
        results.extend(group_results)
        if selection is not None and group_settings.role == "worker":
            launched = [result.issue_number for result in group_results if result.ok]
            for number in launched:
                role_selection.stamp_launch(
                    group_settings.sessions_dir, number, "worker", selection
                )
            if launched and tier is None:
                role_selection.emit_fallback_selected(
                    app.write_gate, role="worker", selection=selection, numbers=launched
                )
            elif launched:
                model_tier.emit_tier_selected(
                    app.write_gate, tier=tier, selection=selection, numbers=launched
                )
    if len(groups) > 1:
        _wf.write_session_manifest(
            app._layout.session_manifest, requests, adapter=manifest_adapter_label(adapters)
        )
        write_session_results(app._layout.session_results, results)
    permit._launch_lock.note_launch_done()
    return results
