"""Cloud-session footer strip pass lane for ``OrchestratorApp`` (issue #3609)."""

from __future__ import annotations

import logging

from charlie_work.local_work_park import publishes_pull_requests


def _maybe_strip_cloud_session_footers(self) -> None:
    """Strip Claude cloud-session footers from this repo's open GitHub text.

    Lane body for ``pass_deadline.run_deadline_guarded_maintenance``. The
    scan is contained here so a transport or state failure can never make the
    daemon's pass fail; the item cursor is only advanced for items the scan
    fully processed, so a failed read or edit is retried on a later pass.
    """
    from charlie_work.cloud_session_footer_scan import scan_cloud_session_footers

    if self.dry_run:
        return
    if not publishes_pull_requests(self.gh):
        return
    cloud = getattr(self.config, "cloud", None)
    if not getattr(cloud, "strip_session_footer", True):
        return
    try:
        scan_cloud_session_footers(self, state_file=self.paths.state_file)
    except Exception:  # noqa: BLE001 - containment is deliberate; see docstring
        logging.getLogger(__name__).warning(
            "cloud_session_footer: strip pass failed", exc_info=True
        )
