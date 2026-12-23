from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import host as _host
from . import layout
from .atomic_write import write_json_atomic
from .fleet_paths import warn_fleet_dir_virtualization_on_write
from .instrumentation import _db_path, close_db
from .supervisor_lifecycle import read_supervisor_heartbeat, supervisor_heartbeat_path
from .command_result import CommandResult
from .write_gate import WriteGate

logger = logging.getLogger(__name__)

FLEET_PAUSED = "fleet_paused"
FLEET_RESUMED = "fleet_resumed"

PAUSE_CONSEQUENCE = (
    "runner allocation is driven by the same supervisor pass, so CI capacity "
    "stays frozen at the last converged parked floor until `charlie fleet resume`"
)


def _fleet_write_gate(fleet_dir_override: str | None) -> WriteGate:
    return WriteGate(
        dry_run=False,
        state_path=supervisor_heartbeat_path(fleet_dir_override),
        repo="fleet",
    )


def write_fleet_pause(fleet_dir_override: str | None, *, reason: str | None = None) -> Path:
    path = layout.fleet_pause_path(fleet_dir_override)
    warn_fleet_dir_virtualization_on_write(path, context=f"writing {layout.FLEET_PAUSE_FILENAME}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "fleet_pause",
        "paused_at": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "reason": reason,
        "requester_pid": os.getpid(),
    }
    write_json_atomic(path, payload)
    try:
        write_gate = _fleet_write_gate(fleet_dir_override)
        write_gate.log_event(kind=FLEET_PAUSED, payload={"flag": str(path), "reason": reason})
    except Exception:  # noqa: BLE001 - audit must not mask the recorded write
        logger.warning("could not record %s event", FLEET_PAUSED, exc_info=True)
    return path


def read_fleet_pause(fleet_dir_override: str | None) -> dict[str, Any] | None:
    path = layout.fleet_pause_path(fleet_dir_override)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        logger.warning("unreadable fleet pause flag %s; treating as paused", path)
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("malformed fleet pause flag %s; treating as paused", path)
        return {}
    return data if isinstance(data, dict) else {}


def fleet_pause_pending(fleet_dir_override: str | None) -> bool:
    return read_fleet_pause(fleet_dir_override) is not None


def clear_fleet_pause(fleet_dir_override: str | None) -> bool:
    path = layout.fleet_pause_path(fleet_dir_override)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def fleet_pause_status(fleet_dir_override: str | None) -> dict[str, Any] | None:
    flag = read_fleet_pause(fleet_dir_override)
    if flag is None:
        return None
    return {
        "paused": True,
        "paused_at": flag.get("paused_at"),
        "reason": flag.get("reason"),
        "flag": str(layout.fleet_pause_path(fleet_dir_override)),
        "consequence": PAUSE_CONSEQUENCE,
    }


PASS_RUNNING_DEST = "runs_pass"


def mark_pass_running(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ignore-pause",
        action="store_true",
        default=False,
        dest="ignore_pause",
        help=(
            f"Run even though the fleet is paused ({layout.FLEET_PAUSE_FILENAME} present, #1776). "
            "For a deliberate operator one-shot; logged as an override."
        ),
    )
    parser.set_defaults(**{PASS_RUNNING_DEST: True})


def ignore_pause_requested(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "ignore_pause", False))


class PauseAwareApp(Protocol):
    fleet_dir_override: str | None
    ignore_pause: bool


def launch_pause_fields(app: PauseAwareApp) -> dict[str, Any] | None:
    if app.ignore_pause:
        return None
    flag = read_fleet_pause(app.fleet_dir_override)
    if flag is None:
        return None
    return {"paused_at": flag.get("paused_at"), "pause_reason": flag.get("reason")}


def _command_label(args: argparse.Namespace) -> str:
    fleet_command = getattr(args, "fleet_command", None)
    parts = [str(args.command)] + ([str(fleet_command)] if fleet_command else [])
    return " ".join(parts)


def refuse_pass_while_paused(args: argparse.Namespace) -> CommandResult | None:
    if not getattr(args, PASS_RUNNING_DEST, False):
        return None
    fleet_dir_override = getattr(args, "fleet_dir", None)
    flag = read_fleet_pause(fleet_dir_override)
    if flag is None:
        return None
    command = _command_label(args)
    flag_path = layout.fleet_pause_path(fleet_dir_override)
    reason = flag.get("reason")
    if ignore_pause_requested(args):
        logger.warning(
            "--ignore-pause: running `charlie %s` although the fleet is paused (%s present, "
            "paused_at=%s, reason=%s)",
            command,
            flag_path,
            flag.get("paused_at"),
            reason,
        )
        return None
    message = (
        f"fleet paused ({layout.FLEET_PAUSE_FILENAME} present at {flag_path}); "
        f"`charlie {command}` not started -- no self-deploy, no dispatch. "
        "`charlie fleet resume` clears the pause; --ignore-pause forces a one-shot."
    )
    logger.warning(message)
    return CommandResult(
        True,
        message,
        {
            "fleet_paused": True,
            "exit_reason": FLEET_PAUSED,
            "command": command,
            "flag": str(flag_path),
            "paused_at": flag.get("paused_at"),
            "reason": reason,
        },
    )


def _supervisor_live(fleet_dir_override: str | None) -> bool:
    heartbeat = read_supervisor_heartbeat(fleet_dir_override)
    return bool(
        heartbeat
        and not heartbeat.get("exited_at")
        and isinstance(heartbeat.get("pid"), int)
        and _host.current().probe.is_alive(heartbeat["pid"])
    )


_SLOW_CLOSE_NOTICE_SECONDS = 5.0


def _close_fleet_events_db(fleet_dir_override: str | None) -> None:
    state_path = supervisor_heartbeat_path(fleet_dir_override)
    started = _host.current().clock.monotonic()
    try:
        close_db(state_path)
    except Exception:  # noqa: BLE001 - a failed close must not fail the command
        logger.warning("could not close events database for %s", state_path, exc_info=True)
        return
    elapsed = _host.current().clock.monotonic() - started
    if elapsed > _SLOW_CLOSE_NOTICE_SECONDS:
        print(
            f"closing {_db_path(state_path)} took {elapsed:.1f}s",
            file=sys.stderr,
        )


def register_fleet_pause_subparsers(subparsers: argparse._SubParsersAction) -> None:
    pause = subparsers.add_parser(
        "pause",
        help=(
            "Pause the fleet (#1776): write fleet-pause.json so the supervisor "
            "exits cleanly at its next pass boundary and the scheduled-task "
            "launcher refuses to restart it. Nothing is killed; live workers "
            "and CI listeners are untouched. Undo with `fleet resume`."
        ),
    )
    pause.add_argument("--reason", default=None, help="Free-text reason recorded in the flag.")
    subparsers.add_parser(
        "resume",
        help="Remove the pause flag; the next watchdog tick relaunches the supervisor (#1776).",
    )


def run_fleet_pause(args: argparse.Namespace) -> CommandResult:
    flag_path = layout.fleet_pause_path(args.fleet_dir)
    reason = getattr(args, "reason", None)
    if args.dry_run:
        return CommandResult(
            True,
            f"dry-run: would write pause flag to {flag_path}",
            {"dry_run": True, "flag": str(flag_path), "reason": reason},
        )
    already = read_fleet_pause(args.fleet_dir) is not None
    path = write_fleet_pause(args.fleet_dir, reason=reason)
    _close_fleet_events_db(args.fleet_dir)
    live = _supervisor_live(args.fleet_dir)
    message = f"fleet paused ({path})"
    if already:
        message += " [was already paused; reason updated]"
    message += (
        "; the supervisor exits at its next pass boundary (workers and listeners untouched)"
        if live
        else "; no live supervisor detected"
    )
    message += f"; {PAUSE_CONSEQUENCE}"
    return CommandResult(
        True,
        message,
        {
            "flag": str(path),
            "reason": reason,
            "already_paused": already,
            "supervisor_live": live,
            "consequence": PAUSE_CONSEQUENCE,
        },
    )


def run_fleet_resume(args: argparse.Namespace) -> CommandResult:
    flag_path = layout.fleet_pause_path(args.fleet_dir)
    if args.dry_run:
        return CommandResult(
            True,
            f"dry-run: would remove pause flag {flag_path}",
            {"dry_run": True, "flag": str(flag_path)},
        )
    removed = clear_fleet_pause(args.fleet_dir)
    if removed:
        try:
            write_gate = _fleet_write_gate(args.fleet_dir)
            write_gate.log_event(
                # event-consumer: audit-only -- operator resume record; the flag's absence
                kind=FLEET_RESUMED,
                payload={"flag": str(flag_path)},
            )
        except Exception:  # noqa: BLE001 - audit must not mask the removal
            logger.warning("could not record %s event", FLEET_RESUMED, exc_info=True)
    _close_fleet_events_db(args.fleet_dir)
    message = (
        "fleet resumed; the next charlie-fleet-pass tick relaunches the supervisor"
        if removed
        else "fleet was not paused"
    )
    return CommandResult(True, message, {"flag": str(flag_path), "removed": removed})
