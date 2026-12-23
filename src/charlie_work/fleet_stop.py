from __future__ import annotations

import argparse
import json
import logging
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import layout
from .atomic_write import write_json_atomic
from .fleet_paths import warn_fleet_dir_virtualization_on_write
from . import host as _host
from .instrumentation import log_event
from .supervisor_lifecycle import read_supervisor_heartbeat, supervisor_heartbeat_path
from .command_result import CommandResult

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .fleet_dispatch import FleetLocalSnapshot

logger = logging.getLogger(__name__)


FLEET_STOP_REQUESTED = "fleet_stop_requested"


def write_fleet_stop_request(fleet_dir_override: str | None, *, drain: bool) -> Path:
    path = layout.fleet_stop_request_path(fleet_dir_override)
    warn_fleet_dir_virtualization_on_write(
        path, context=f"writing {layout.FLEET_STOP_REQUEST_FILENAME}"
    )
    replaced_prior = read_fleet_stop_request(fleet_dir_override) is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "fleet_stop_request",
        "requested_at": datetime.now(UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "drain": drain,
        "requester_pid": os.getpid(),
    }
    write_json_atomic(path, payload)
    try:
        log_event(
            supervisor_heartbeat_path(fleet_dir_override),
            FLEET_STOP_REQUESTED,
            {
                "drain": drain,
                "marker": str(path),
                "replaced_prior_request": replaced_prior,
            },
            repo="fleet",
        )
    except Exception:  # noqa: BLE001 - audit must not mask the recorded write
        logger.warning("could not record %s event", FLEET_STOP_REQUESTED, exc_info=True)
    return path


def read_fleet_stop_request(
    fleet_dir_override: str | None,
) -> dict[str, Any] | None:
    path = layout.fleet_stop_request_path(fleet_dir_override)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        logger.warning("unreadable fleet stop-request marker %s; ignoring", path)
        return None
    if not isinstance(data, dict):
        return None
    return data


def clear_fleet_stop_request(fleet_dir_override: str | None) -> bool:
    path = layout.fleet_stop_request_path(fleet_dir_override)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("could not remove fleet stop-request marker %s", path)
        return False
    return True


def fleet_stop_pending(fleet_dir_override: str | None) -> bool:
    return read_fleet_stop_request(fleet_dir_override) is not None


def fleet_live_worker_count(snapshot: FleetLocalSnapshot) -> int:
    return sum(repo_snap.live_count for _, repo_snap in snapshot.repo_snapshots)


def apply_fleet_drain_config(config: OrchestratorConfig) -> OrchestratorConfig:
    return replace(
        config,
        review_dispatch=replace(config.review_dispatch, enabled=False),
    )


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


class FleetStopState:
    def __init__(self) -> None:
        self._draining = False
        self._live_reported: int | None = None

    @property
    def draining(self) -> bool:
        return self._draining

    def poll_stop_marker(self, fleet_dir_override: str | None) -> str | None:
        request = read_fleet_stop_request(fleet_dir_override)
        if request is None:
            return None
        if request.get("drain"):
            if not self._draining:
                self._draining = True
                print(
                    f"[{_now_hms()}] operator drain requested: no new "
                    "dispatch; exiting when live workers reach 0",
                    flush=True,
                )
            return None
        clear_fleet_stop_request(fleet_dir_override)
        print(
            f"[{_now_hms()}] operator stop requested; exiting (live workers untouched)",
            flush=True,
        )
        return "operator_stop"

    def drain_tick(
        self,
        fleet_dir_override: str | None,
        snapshot: FleetLocalSnapshot,
        *,
        pass_due: bool,
    ) -> bool:
        if not self._draining:
            return False
        live_workers = fleet_live_worker_count(snapshot)
        if live_workers != self._live_reported:
            self._live_reported = live_workers
            print(
                f"[{_now_hms()}] drain: {live_workers} live worker(s) remaining",
                flush=True,
            )
        if live_workers != 0 or pass_due:
            return False
        self._consume_and_announce(fleet_dir_override)
        return True

    def drain_complete_if_empty(
        self, fleet_dir_override: str | None, snapshot: FleetLocalSnapshot
    ) -> bool:
        if not self._draining or fleet_live_worker_count(snapshot) != 0:
            return False
        self._consume_and_announce(fleet_dir_override)
        return True

    def _consume_and_announce(self, fleet_dir_override: str | None) -> None:
        clear_fleet_stop_request(fleet_dir_override)
        print(f"[{_now_hms()}] drain complete: 0 live workers; exiting", flush=True)


def supervise_loop_interrupted_result() -> CommandResult:
    print("supervise-loop: interrupted; not relaunching", flush=True)
    return CommandResult(
        True,
        "supervise-loop: interrupted; not relaunching",
        {"interrupted": True},
    )


def register_fleet_stop_subparser(
    subparsers: argparse._SubParsersAction,
) -> None:
    fleet_stop = subparsers.add_parser(
        "stop",
        help=(
            "Ask the running fleet supervisor to stop by writing a "
            "stop-request marker in the fleet dir (#1716). This is the only "
            "clean stop for the hidden scheduled-task deployment, which has "
            "no console to Ctrl+C. A plain stop exits at the next pass "
            "boundary with live workers untouched; --drain additionally "
            "suppresses new dispatch and exits once live workers reach zero. "
            "The marker is consumed when honored, so the charlie-fleet-pass "
            "trigger can relaunch a clean supervisor on its next tick — "
            "disable the task first if the fleet must stay down (see "
            "docs/RUNBOOK.md)."
        ),
    )
    fleet_stop.add_argument(
        "--drain",
        action="store_true",
        help=(
            "Suppress new dispatch (workers, rework, review workers) and "
            "exit once live workers reach zero instead of stopping at the "
            "next pass boundary."
        ),
    )


def run_fleet_stop(args: argparse.Namespace) -> CommandResult:
    drain = bool(getattr(args, "drain", False))
    marker_path = layout.fleet_stop_request_path(args.fleet_dir)

    if args.dry_run:
        return CommandResult(
            True,
            f"dry-run: would write {'drain' if drain else 'stop'} request to {marker_path}",
            {"dry_run": True, "drain": drain, "marker": str(marker_path)},
        )

    prior = read_fleet_stop_request(args.fleet_dir)
    path = write_fleet_stop_request(args.fleet_dir, drain=drain)

    heartbeat = read_supervisor_heartbeat(args.fleet_dir)
    supervisor_live = bool(
        heartbeat
        and not heartbeat.get("exited_at")
        and isinstance(heartbeat.get("pid"), int)
        and _host.current().probe.is_alive(heartbeat["pid"])
    )

    from .fleet_dispatch import probe_fleet_watchdog

    watchdog = probe_fleet_watchdog()
    if watchdog.armed is True:
        watchdog_hint = (
            "the charlie-fleet-pass task is armed and relaunches the fleet on "
            "its next tick; disable the task first if the fleet must stay down"
        )
    elif watchdog.armed is False:
        watchdog_hint = (
            "the charlie-fleet-pass task is disabled; the fleet stays down "
            "until it is re-enabled or supervise is started manually"
        )
    else:
        watchdog_hint = (
            "could not probe the charlie-fleet-pass task; if enabled, its "
            "trigger relaunches the fleet on its next tick"
        )

    if drain:
        action = "the supervisor dispatches nothing new and exits when live workers reach 0"
    else:
        action = "the supervisor exits at its next pass boundary (live workers untouched)"
    message = f"stop request recorded at {path}: {action}"
    if not supervisor_live:
        message += "; no live supervisor detected — the request takes effect on the next start"
    message += f"; {watchdog_hint}"

    return CommandResult(
        True,
        message,
        {
            "marker": str(path),
            "drain": drain,
            "replaced_prior_request": prior is not None,
            "supervisor_live": supervisor_live,
            "watchdog_armed": watchdog.armed,
            "watchdog_detail": watchdog.detail,
        },
    )
