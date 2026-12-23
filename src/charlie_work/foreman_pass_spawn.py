from __future__ import annotations

import logging
import sys
from typing import Any

from . import layout
from .fleet_paths import fleet_dir
from .fleet_pause import fleet_pause_pending
from .foreman_config import ForemanConfig
from .host import current as _host_current
from .instrumentation import log_event
from .supervise import orchestrator_root

logger = logging.getLogger(__name__)


def _foreman_pass_cadence(global_config: Any, *, dry_run: bool) -> tuple[bool, float]:
    foreman_cfg = getattr(global_config, "foreman", None)
    if foreman_cfg is None:
        foreman_cfg = ForemanConfig()
    enabled = bool(foreman_cfg.enabled) and not dry_run
    return enabled, float(foreman_cfg.pass_interval_minutes) * 60.0


def _foremen_present(fleet_dir_override: str | None) -> bool:
    root = fleet_dir(override=fleet_dir_override) / layout.FOREMEN_DIRNAME
    try:
        return any(entry.is_dir() and not entry.name.startswith("_") for entry in root.iterdir())
    except OSError:
        return False


def _maybe_start_foreman_pass(
    child: Any | None,
    last_started_at: float,
    *,
    now: float,
    interval_seconds: float,
    enabled: bool,
    fleet_dir_override: str | None,
) -> tuple[Any | None, float]:
    if child is not None:
        if child.poll() is None:
            return child, last_started_at
        child = None
    if (now - last_started_at) < interval_seconds:
        return None, last_started_at
    if (
        not enabled
        or not _foremen_present(fleet_dir_override)
        or fleet_pause_pending(fleet_dir_override)
    ):
        return None, last_started_at
    argv = (
        sys.executable,
        "-m",
        "charlie_work",
        "--fleet-dir",
        str(fleet_dir(override=fleet_dir_override)),
        "scheme",
    )
    started = _host_current().foreman_pass_launch.launch(argv, cwd=orchestrator_root())
    if started.error is not None or started.child is None:
        # write-gate-exempt(issue=3122): fleet-level event, no write_gate receiver — mirrors the spawn failure into the fleet events.db.
        log_event(  # event-consumer: audit-only — the retry next interval is the recovery path
            layout.state_file_path(fleet_dir(override=fleet_dir_override)),
            "foreman_pass_start_failed",
            {"argv": list(argv), "error": started.error or "no child returned"},
        )
        return None, now
    logger.info("foreman pass child spawned: %s", " ".join(argv))
    return started.child, now
