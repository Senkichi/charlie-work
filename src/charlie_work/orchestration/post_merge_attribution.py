from __future__ import annotations

import logging
from datetime import datetime

from charlie_work.local_work_park import publishes_pull_requests


def _maybe_post_merge_attribution(self, *, now: datetime | None = None) -> None:
    from charlie_work.post_merge_attribution_scan import (
        probe_merged_main_ci,
        scan_followup_pr_attribution,
    )

    if self.dry_run:
        return
    if not publishes_pull_requests(self.gh):
        return
    try:
        probe_merged_main_ci(self, state_file=self.paths.state_file, now=now)
    except Exception:  # noqa: BLE001 - containment is deliberate; see docstring
        logging.getLogger(__name__).warning(
            "post_merge_attribution: main-CI probe pass failed", exc_info=True
        )
    try:
        scan_followup_pr_attribution(self, state_file=self.paths.state_file)
    except Exception:  # noqa: BLE001 - containment is deliberate; see docstring
        logging.getLogger(__name__).warning(
            "post_merge_attribution: follow-up scan pass failed", exc_info=True
        )
