from __future__ import annotations

import datetime
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import layout
from .atomic_write import write_json_atomic
from .command_result import CommandResult
from .instrumentation import log_event
from .state import utc_now
from .subprocess_runner import RunResult, command_failure_message, run_captured

SELF_DEPLOY_SYNC_STARVED_KIND = "self_deploy_sync_starved"

DEFAULT_SYNC_STARVATION_SECONDS = 14400


@dataclass(frozen=True)
class SyncDeferral:
    starved: bool
    marker_age_seconds: float | None


def _pending_sync_marker_path(state_root: Path) -> Path:
    return layout.pending_sync_path(state_root)


def _write_marker(
    path: Path, from_sha: str, to_sha: str, *, starved_notified: bool = False
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    prior = _read_marker(path)
    prior_written = prior.get("written_at")
    payload: dict[str, Any] = {
        "from_sha": from_sha,
        "to_sha": to_sha,
        "written_at": (
            prior_written if _parse_marker_timestamp(prior_written) is not None else utc_now()
        ),
    }
    if starved_notified or prior.get("starved_notified"):
        payload["starved_notified"] = True
    write_json_atomic(path, payload)


def _read_marker(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse_marker_timestamp(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed


def _pending_sync_age_seconds(
    marker: dict[str, Any] | None, *, now: datetime.datetime
) -> float | None:
    if not marker:
        return None
    start = _parse_marker_timestamp(marker.get("written_at"))
    if start is None:
        return None
    return (now - start).total_seconds()


def _clear_marker(path: Path) -> None:
    path.unlink(missing_ok=True)


def record_sync_deferral(
    marker_path: Path,
    prior_marker: dict[str, Any] | None,
    *,
    from_sha: str,
    to_sha: str,
    live_count: int,
    starvation_seconds: int,
    state_path: Path,
    now: datetime.datetime | None = None,
) -> SyncDeferral:
    marker_age = _pending_sync_age_seconds(
        prior_marker, now=now or datetime.datetime.now(datetime.UTC)
    )
    starved = (
        starvation_seconds > 0 and marker_age is not None and marker_age >= starvation_seconds
    )
    _write_marker(marker_path, from_sha, to_sha)
    if starved and not (prior_marker or {}).get("starved_notified"):
        # write-gate-exempt(issue=1855): durable events.db signal, outside state lock
        log_event(
            state_path,
            SELF_DEPLOY_SYNC_STARVED_KIND,
            {
                "pending_seconds": int(marker_age or 0),
                "starvation_seconds": starvation_seconds,
                "live_count": live_count,
                "from_sha": from_sha,
                "to_sha": to_sha,
            },
        )
        _write_marker(marker_path, from_sha, to_sha, starved_notified=True)
    return SyncDeferral(starved=starved, marker_age_seconds=marker_age)


SELF_DEPLOY_BOOT_SYNC_KIND = "self_deploy_boot_sync"

BOOT_SYNC_EXIT_REASON = "boot_sync"

_BOOT_SYNC_PROBE_TIMEOUT_SECONDS = 30
_BOOT_SYNC_SYNC_TIMEOUT_SECONDS = 300

_BOOT_SYNC_CHECK_CMD: tuple[str, ...] = ("uv", "sync", "--locked", "--check", "--inexact")

POST_SYNC_CLEAN = "clean"
POST_SYNC_DRIFT = "drift"
POST_SYNC_INCONCLUSIVE = "inconclusive"
POST_SYNC_SKIPPED = "skipped"


@dataclass(frozen=True)
class BootSyncRepair:
    detected_via: str | None = None
    synced: bool = False
    deferred: bool = False
    detail: str | None = None


def heal_pending_sync_at_boot(
    repo_root: Path,
    *,
    state_root: Path,
    live_count: Callable[[], int],
    run_command: Callable[..., RunResult] = run_captured,
    probe_timeout_seconds: int = _BOOT_SYNC_PROBE_TIMEOUT_SECONDS,
    sync_timeout_seconds: int = _BOOT_SYNC_SYNC_TIMEOUT_SECONDS,
) -> BootSyncRepair:
    marker_path = layout.pending_sync_path(state_root)
    state_path = layout.state_file_path(state_root)
    try:
        return _boot_sync_repair(
            repo_root,
            marker_path=marker_path,
            state_path=state_path,
            live_count=live_count,
            run_command=run_command,
            probe_timeout_seconds=probe_timeout_seconds,
            sync_timeout_seconds=sync_timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 -- startup backstop; never break boot
        detail = f"{type(exc).__name__}: {exc}"
        try:
            # write-gate-exempt(issue=2312): durable events.db signal, outside state lock
            log_event(
                state_path,
                SELF_DEPLOY_BOOT_SYNC_KIND,
                {
                    "detected_via": None,
                    "deferred": False,
                    "synced": False,
                    "error": detail,
                },
            )
        except Exception:  # noqa: BLE001 -- even the state path may be unwritable
            pass
        return BootSyncRepair(detail=detail)


def _boot_sync_repair(
    repo_root: Path,
    *,
    marker_path: Path,
    state_path: Path,
    live_count: Callable[[], int],
    run_command: Callable[..., RunResult],
    probe_timeout_seconds: int,
    sync_timeout_seconds: int,
) -> BootSyncRepair:
    marker = _read_marker(marker_path) if marker_path.exists() else None
    detected_via: str | None = None
    if marker:
        head_res = run_command(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            timeout_seconds=probe_timeout_seconds,
        )
        to_sha = marker.get("to_sha")
        if head_res.ok and to_sha and head_res.stdout.strip() == to_sha:
            detected_via = "marker"
    if detected_via is None and (repo_root / "uv.lock").exists():
        probe_cmd = list(_BOOT_SYNC_CHECK_CMD)
        probe = run_command(
            probe_cmd,
            cwd=repo_root,
            timeout_seconds=probe_timeout_seconds,
        )
        if probe.returncode == 1:
            detected_via = "probe"
        elif probe.returncode != 0:
            detail = command_failure_message(probe_cmd, probe, "uv sync --check failed")
            # write-gate-exempt(issue=2312): durable events.db signal, outside state lock
            log_event(
                state_path,
                SELF_DEPLOY_BOOT_SYNC_KIND,
                {
                    "detected_via": None,
                    "deferred": False,
                    "synced": False,
                    "error": detail,
                },
            )
            return BootSyncRepair(detail=detail)
    if detected_via is None:
        return BootSyncRepair()

    live = live_count()
    if live > 0:
        # write-gate-exempt(issue=2312): durable events.db signal, outside state lock
        log_event(
            state_path,
            SELF_DEPLOY_BOOT_SYNC_KIND,
            {
                "detected_via": detected_via,
                "deferred": True,
                "synced": False,
                "live_count": live,
            },
        )
        return BootSyncRepair(
            detected_via=detected_via,
            deferred=True,
            detail=f"{live} live fleet runner(s) still active",
        )

    sync_cmd = ["uv", "sync", "--locked", "--inexact"]
    sync_res = run_command(
        sync_cmd,
        cwd=repo_root,
        timeout_seconds=sync_timeout_seconds,
    )
    if not sync_res.ok:
        detail = command_failure_message(sync_cmd, sync_res, "uv sync failed")
        # write-gate-exempt(issue=2312): durable events.db signal, outside state lock
        log_event(
            state_path,
            SELF_DEPLOY_BOOT_SYNC_KIND,
            {
                "detected_via": detected_via,
                "deferred": False,
                "synced": False,
                "error": detail,
            },
        )
        return BootSyncRepair(detected_via=detected_via, detail=detail)

    post_sync_check = POST_SYNC_SKIPPED
    if (repo_root / "uv.lock").exists():
        post_probe = run_command(
            list(_BOOT_SYNC_CHECK_CMD),
            cwd=repo_root,
            timeout_seconds=probe_timeout_seconds,
        )
        if post_probe.returncode == 0:
            post_sync_check = POST_SYNC_CLEAN
        elif post_probe.returncode == 1:
            post_sync_check = POST_SYNC_DRIFT
        else:
            post_sync_check = POST_SYNC_INCONCLUSIVE

    cleared = False
    if marker:
        _clear_marker(marker_path)
        cleared = True

    if post_sync_check == POST_SYNC_DRIFT:
        detail = (
            f"{' '.join(sync_cmd)} succeeded but "
            f"{' '.join(_BOOT_SYNC_CHECK_CMD)} still reports drift: the sync did not "
            "converge; not requesting a restart (it would repeat the same sync)"
        )
        # write-gate-exempt(issue=2312): durable events.db signal, outside state lock
        log_event(
            state_path,
            SELF_DEPLOY_BOOT_SYNC_KIND,
            {
                "detected_via": detected_via,
                "deferred": False,
                "synced": False,
                "post_sync_check": post_sync_check,
                "cleared_marker": cleared,
                "error": detail,
            },
        )
        return BootSyncRepair(detected_via=detected_via, detail=detail)

    # write-gate-exempt(issue=2312): durable events.db signal, outside state lock
    log_event(
        state_path,
        SELF_DEPLOY_BOOT_SYNC_KIND,
        {
            "detected_via": detected_via,
            "deferred": False,
            "synced": True,
            "post_sync_check": post_sync_check,
            "cleared_marker": cleared,
        },
    )
    return BootSyncRepair(detected_via=detected_via, synced=True)


class _Releasable(Protocol):
    def release(self) -> None: ...


class _WatchdogProbeLike(Protocol):
    @property
    def armed(self) -> bool | None: ...


def boot_sync_restart_result(
    repair: BootSyncRepair,
    *,
    lock: _Releasable,
    fleet_dir_override: str | None,
    restart_exit_reasons: frozenset[str],
    probe_watchdog: Callable[[], _WatchdogProbeLike],
    alert_watchdog_not_armed: Callable[..., None],
) -> CommandResult:
    watchdog = probe_watchdog()
    if watchdog.armed is False:
        alert_watchdog_not_armed(
            watchdog,
            exit_reason=BOOT_SYNC_EXIT_REASON,
            notify_config=None,
            notify_enabled=False,
            fleet_dir_override=fleet_dir_override,
            now_str=datetime.datetime.now().strftime("%H:%M:%S"),
        )
    lock.release()
    return CommandResult(
        True,
        f"boot repair synced via {repair.detected_via}; restarting for new deps",
        {
            "exit_reason": BOOT_SYNC_EXIT_REASON,
            "restart_requested": BOOT_SYNC_EXIT_REASON in restart_exit_reasons,
        },
    )
