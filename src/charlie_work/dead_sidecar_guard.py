from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from . import worker_fate
from .config import OrchestratorConfig
from .worker import iter_workers

logger = logging.getLogger(__name__)


def classify_dead_sidecars(
    sessions_dir: Path,
    issue_number: int,
    config: OrchestratorConfig | None,
    *,
    now: datetime | None = None,
) -> tuple[str, ...]:
    resolved: list[str] = []
    try:
        views = [
            view
            for view in iter_workers(sessions_dir)
            if view.issue_number == issue_number and view.failure_kind is None
        ]
        for view in views:
            if view.is_alive():
                continue
            profile = worker_fate.profile_for(view.adapter_kind)
            if profile is None or profile.record_failure is None:
                continue
            kind, _until = profile.record_failure(
                sessions_dir, issue_number, config=config, now=now
            )
            if kind is not None:
                resolved.append(kind)
    except Exception:
        logger.warning("dead-sidecar classification failed issue=%d", issue_number, exc_info=True)
    return tuple(resolved)
