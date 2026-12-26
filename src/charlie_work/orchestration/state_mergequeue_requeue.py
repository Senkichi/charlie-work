from __future__ import annotations

from typing import Any

from charlie_work.merge_path.gather import persisted_from
import charlie_work.workflow as _wf


def _request_mergequeue_requeue_rework(
    self,
    pr: dict[str, Any],
    issue_number: int,
    decision: dict[str, Any],
    *,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    label = self.config.auto_merge.mergequeue_label or "mergequeue"
    summary = (
        f"The merge queue (label {label!r}) kept reverting this PR at its current "
        "head: the queue branch's CI -- the merge of this PR into the base branch "
        "Aviator builds as its mq-bot-* branch -- failed deterministically while "
        "the PR's own checks stayed green, so the fleet stopped re-adding the "
        "label. Reproduce the base-branch merge locally, find what only fails on "
        "the combined tree (typically an interaction with work that merged after "
        "this head, or a check that behaves differently on a merge commit), fix "
        "it, and push. The code changes are already approved; do not re-litigate "
        "the review."
    )
    requested_at = _wf.utc_now()
    snapshot = _wf.load_state_locked(self.paths.state_file)
    pr_state = snapshot.get("prs", {}).get(str(int(pr["number"])), {})
    merged_extra_state = {"mergequeue_requeue_rework_requested_at": requested_at}
    if extra_state:
        merged_extra_state.update(extra_state)
    return self._route_to_rework(
        pr,
        issue_number,
        decision,
        summary,
        "mergequeue_requeue_rework_requested",
        extra_payload={
            "mergequeue_requeue_rework_requested_at": requested_at,
            "mergequeue_label": label,
            "consecutive_mergequeue_requeues": persisted_from(pr_state).mergequeue_requeues,
        },
        extra_state=merged_extra_state,
    )
