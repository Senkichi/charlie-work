from __future__ import annotations

import logging

from . import layout

logger = logging.getLogger(__name__)


def count_fleet_live_sessions_with_adapter_kinds(
    fleet_dir_override: str | None,
) -> tuple[int, dict[str, int], list[str]]:
    from .fleet_registry import _iter_registered_repo_contexts
    from .live_session_count import (
        WORKER_LANE,
        count_live_sessions_with_adapter_kinds,
        read_fleet_census_state,
    )

    total_live_count = 0
    totals_by_kind: dict[str, int] = {}
    skipped_repos: list[str] = []

    for name_with_owner, repo_root, state_dir, repo_config in _iter_registered_repo_contexts(
        fleet_dir_override, skipped_repos
    ):
        sessions_dir = layout.resolve_state_child(
            repo_config.devin.sessions_dir,
            repo_root=repo_root,
            default=layout.sessions_dir_default(state_dir),
        )
        if not sessions_dir.exists():
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: "
                f"sessions_dir {sessions_dir} does not exist"
            )
            skipped_repos.append(name_with_owner)
            continue

        state_file = layout.state_file_path(state_dir)
        snapshot = read_fleet_census_state(state_file, name_with_owner)
        if snapshot is None:
            skipped_repos.append(name_with_owner)
            state_file = None
        repo_total, repo_kinds = count_live_sessions_with_adapter_kinds(
            sessions_dir,
            state_file,
            WORKER_LANE,
            state_snapshot=snapshot,
        )
        total_live_count += repo_total
        for kind, count in repo_kinds.items():
            totals_by_kind[kind] = totals_by_kind.get(kind, 0) + count

    return total_live_count, totals_by_kind, skipped_repos
