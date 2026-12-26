from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .github import GitHubError, label_names
from .issue_priority import is_critical
from .state import StateLockBusy, load_state_locked, operator_claimed_issues

if TYPE_CHECKING:
    from .workflow import OrchestratorApp

logger = logging.getLogger(__name__)


def _ready_critical_issue_numbers(app: OrchestratorApp, prefix: str) -> list[int]:
    claimed = operator_claimed_issues(load_state_locked(app.paths.state_file))
    critical = [
        issue
        for issue in app.gh.issue_list(labels=[app.config.labels.ready])
        if is_critical(label_names(issue), prefix) and app._is_dispatchable(issue, claimed)
    ]
    if not critical:
        return []
    unblocked, _blocked, _open_blockers = app._filter_blocked_issues(critical)
    return sorted(int(issue["number"]) for issue in unblocked)


def critical_fresh_reserve(app: OrchestratorApp, wave_limit: int) -> int:
    prefix = app.config.labels.priority_prefix
    if wave_limit <= 0 or not prefix:
        return 0
    try:
        numbers = _ready_critical_issue_numbers(app, prefix)
        if not numbers:
            return 0
        headroom = app._apply_concurrency_governor(
            wave_limit, apply_open_pr_backpressure=True
        ).dispatch_limit
    except (GitHubError, StateLockBusy) as exc:
        logger.warning("priority reserve skipped, could not read ready issues: %s", exc)
        return 0
    reserve = min(len(numbers), wave_limit, max(0, headroom))
    if reserve:
        app.write_gate.log_event(
            # event-consumer: audit-only -- records slots the rework lane left for ready
            "dispatch_priority_reserve",
            {
                "issue_numbers": numbers,
                "reserved": reserve,
                "wave_limit": wave_limit,
                "fresh_headroom": headroom,
            },
        )
    return reserve
