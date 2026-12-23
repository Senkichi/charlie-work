from __future__ import annotations

import charlie_work.workflow as _wf
from typing import Any
from charlie_work import layout, queue_sync_coverage_cache
from charlie_work.github import GitHubError


def _detect_unauthorized_merges(
    self, merged_prs: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    prefix = self.config.dispatch.branch_prefix
    preloaded_coverage_cache = (
        None
        if self.dry_run
        else queue_sync_coverage_cache.load_cache_map(
            layout.queue_sync_coverage_cache_path(self.paths.root)
        )
    )
    review_dispatch_enabled = self.config.review_dispatch.enabled
    if merged_prs is None:
        try:
            merged_prs = self.gh.merged_pr_list()
        except GitHubError as exc:
            self._record_unauthorized_merge_skip(exc)
            return []

    for pr in merged_prs:
        if str(pr.get("state") or "").upper() != "MERGED":
            continue
        if pr.get("isCrossRepository") is True:
            continue
        head = str(pr.get("headRefName") or "")
        if not head.startswith(prefix):
            continue
        raw_number = pr.get("number")
        try:
            pr_number = int(raw_number) if raw_number is not None else None
        except (TypeError, ValueError):
            continue
        if pr_number is None:
            continue
        decision = self._review_decision(pr_number)
        decision_value = decision.get("decision")
        reviewed_head_sha = decision.get("reviewed_head_sha")
        live_head_sha = pr.get("headRefOid")
        approved = decision_value == "approved"
        head_matches = (
            reviewed_head_sha is not None
            and live_head_sha is not None
            and reviewed_head_sha == live_head_sha
        )
        override_authorized = _wf._authorized_override_matches(decision, live_head_sha)
        coverage_result = (
            self._queue_sync_merge_covered(
                pr,
                reviewed_head_sha,
                live_head_sha,
                preloaded_cache=preloaded_coverage_cache,
            )
            if approved and not head_matches and not override_authorized
            else None
        )
        queue_sync_covered = coverage_result is not None and coverage_result.covered
        if (
            (not approved or not head_matches)
            and not override_authorized
            and not queue_sync_covered
        ):
            issue_number = _wf.linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=prefix,
            )
            candidate: dict[str, Any] = {
                "pr": pr_number,
                "issue": issue_number,
                "head": head,
                "decision": decision_value,
                "reviewed_head_sha": reviewed_head_sha,
                "live_head_sha": live_head_sha,
                "review_dispatch_enabled": review_dispatch_enabled,
            }
            if coverage_result is not None:
                if coverage_result.indeterminate:
                    candidate["coverage_check"] = "indeterminate"
                    candidate["coverage_check_error"] = coverage_result.reason
                else:
                    candidate["coverage_check"] = "not_covered"
                    candidate["coverage_reason"] = coverage_result.reason
            candidates.append(candidate)
    reported = self._apply_unauthorized_merge_baseline(candidates)
    reported = self._drop_foreign_unauthorized_merge_findings(reported)
    self._announce_unauthorized_merges(reported)
    return reported
