from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.pr_unlinked_visibility import (
    NO_LINKED_ISSUE_REASON,
    UNLINKED_PR_NOTICE_KEY,
    UNLINKED_PR_RESOLVED_EVENT_KIND,
    UNLINKED_PR_SKIPPED_EVENT_KIND,
    compute_unlinked_pr_resolutions,
    compute_unlinked_pr_transition,
    unlinked_pr_author,
    unlinked_pr_fingerprint,
)
from charlie_work.state import StateLockBusy


def _record_unlinked_pr_skips(
    self,
    entries: list[tuple[dict[str, Any], int]],
    *,
    now: datetime,
    linked_prs: dict[int, int],
    reasons: Mapping[int, str] | None = None,
) -> None:
    if not entries and not linked_prs:
        return
    try:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            emitted = False
            for pr, pr_number in entries:
                fingerprint = unlinked_pr_fingerprint(pr)
                pr_state = dict(state["prs"].get(str(pr_number)) or {})
                marker = pr_state.get(UNLINKED_PR_NOTICE_KEY)
                reason = (reasons or {}).get(pr_number)
                new_marker, event_extra = compute_unlinked_pr_transition(
                    marker, fingerprint, now=now, reason=reason
                )
                if event_extra is None:
                    continue
                author, is_bot = unlinked_pr_author(pr)
                pr_state[UNLINKED_PR_NOTICE_KEY] = new_marker
                state["prs"][str(pr_number)] = pr_state
                state = self._record_event(
                    state,
                    UNLINKED_PR_SKIPPED_EVENT_KIND,  # event-consumer: audit-only -- imported constant (defined in pr_unlinked_visibility.py) rather than a same-file literal, so the AST scanner cannot resolve it; registered "warning" in _LEVEL_BY_KIND and read via query_events(kind="pr_unlinked_skipped") in tests/test_issue_1766_unlinked_pr_visibility.py.
                    {
                        "pr_number": pr_number,
                        "author": author,
                        "is_bot": is_bot,
                        "reason": reason or NO_LINKED_ISSUE_REASON,
                        **fingerprint.as_dict(),
                        **event_extra,
                    },
                    level="warning",
                )
                emitted = True
            for resolution in compute_unlinked_pr_resolutions(state["prs"], linked_prs, now=now):
                pr_state = dict(state["prs"][str(resolution["pr_number"])])
                del pr_state[UNLINKED_PR_NOTICE_KEY]
                state["prs"][str(resolution["pr_number"])] = pr_state
                state = self._record_event(
                    state,
                    UNLINKED_PR_RESOLVED_EVENT_KIND,  # event-consumer: audit-only -- imported constant (defined in pr_unlinked_visibility.py) rather than a same-file literal, so the AST scanner cannot resolve it; registered "info" in _LEVEL_BY_KIND and read via query_events(kind="pr_unlinked_resolved") in tests/test_issue_1781_unlinked_marker_resolution.py.
                    resolution,
                    level="info",
                )
                emitted = True
            if emitted:
                self.write_gate.save_state(state)
    except (OSError, ValueError, StateLockBusy) as exc:
        logging.getLogger(__name__).warning(
            "could not record pr_unlinked_skipped for %d PR(s): %s", len(entries), exc
        )
