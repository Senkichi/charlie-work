from __future__ import annotations

import logging
from pathlib import Path

from charlie_work.local_issue_commits import flush_tracker_writes

logger = logging.getLogger(__name__)

_DEFERRED_KIND = "local_tracker_writes_deferred"


def _flush_pass_tracker_writes(self) -> None:
    if self.dry_run:
        return
    issues_dir = getattr(self.gh, "issues_dir", None)
    if not isinstance(issues_dir, Path):
        return
    result = flush_tracker_writes(
        self.repo_root,
        issues_dir,
        commit_writes=getattr(self.config.local_issues, "commit_writes", True),
    )
    if result.committed:
        logger.info(
            "pass flush committed %d tracker write batch(es): %s",
            len(result.committed),
            ", ".join(result.committed),
        )
    if not result.needs_attention:
        return
    try:
        display = issues_dir.relative_to(self.repo_root).as_posix()
    except ValueError:
        display = issues_dir.as_posix()
    reasons = "; ".join(r for r in (result.defer_reason, result.reason) if r)
    self.write_gate.log_event(
        kind=_DEFERRED_KIND,
        payload={
            "issues_dir": display,
            "left_dirty": list(result.left_dirty),
            "reason": reasons or "unknown",
            "committed": list(result.committed),
            "skipped": result.skipped,
        },
    )
