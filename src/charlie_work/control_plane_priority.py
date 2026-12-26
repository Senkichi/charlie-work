from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import layout
from .instrumentation import log_event
from .supervise import supervisor_runtime_paths

logger = logging.getLogger(__name__)

EVENT_FAILED = "control_plane_priority_failed"


@dataclass(frozen=True)
class PriorityRaiseResult:
    ok: bool
    before: int | None
    after: int | None
    error: str | None = None


def raise_to_normal_priority(state_path: Path | None = None) -> PriorityRaiseResult:
    if os.name != "nt":
        return PriorityRaiseResult(ok=True, before=None, after=None)

    before: int | None = None
    try:
        proc = psutil.Process()
        before = int(proc.nice())
        proc.nice(psutil.NORMAL_PRIORITY_CLASS)
        after = int(proc.nice())
    except Exception as exc:  # noqa: BLE001 -- contract: never raise; main() dispatch must still start
        logger.warning("could not raise control-plane priority to NORMAL: %s", exc)
        if state_path is not None:
            log_event(
                state_path,
                # event-consumer: audit-only -- the warning row is the audit record for a
                EVENT_FAILED,
                {"before": before, "error": str(exc)},
                level="warning",
            )
        return PriorityRaiseResult(ok=False, before=before, after=None, error=str(exc))

    logger.info("control-plane priority class: %s -> %s", before, after)
    return PriorityRaiseResult(ok=True, before=before, after=after)


def raise_supervisor_to_normal() -> PriorityRaiseResult:
    return raise_to_normal_priority(supervisor_runtime_paths(layout.DEFAULT_STATE_DIR).state_file)
