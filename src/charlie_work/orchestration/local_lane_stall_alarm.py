from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.github import GitHubError
from charlie_work.local_lane import kill_switch_stall_payloads


def _local_kill_switch_stall_alarm(self, *, now: Any = None) -> None:
    cfg = self.config
    stall_hours = cfg.local_lane.kill_switch_stall_hours
    if not cfg.local_issues.enabled or stall_hours <= 0:
        return
    try:
        parked = self.gh.issue_list(labels=[cfg.labels.review_ready], state="open")
    except GitHubError:
        return
    payloads = kill_switch_stall_payloads(
        review_dispatch_enabled=cfg.review_dispatch.enabled,
        auto_merge_enabled=cfg.auto_merge.enabled,
        parked=parked,
        issues_state=_wf.load_state_locked(self.paths.state_file).get("issues"),
        stall_hours=stall_hours,
        now=now,
    )
    if not payloads:
        return
    with _wf.state_lock(self.paths.state_file):
        locked = _wf.load_state(self.paths.state_file)
        for payload in payloads:
            locked = self._record_event(locked, "local_lane_kill_switch_stalled", payload)
        self.write_gate.save_state(locked)
