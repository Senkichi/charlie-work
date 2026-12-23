from __future__ import annotations

from typing import Any

from charlie_work.github import GitHubRunResult, label_names


class _BaseCurrentUnset:
    __slots__ = ()


_BASE_CURRENT_UNSET = _BaseCurrentUnset()


def _is_base_currency_gated(self, base_ref: str) -> bool:
    if self.config.auto_merge.require_current_base:
        return True
    return self._is_base_freshness_required(base_ref)


def _is_base_current(self, pr: dict[str, Any]) -> bool | None:
    base_ref = pr.get("baseRefName") or self.config.runners.default_branch
    head_sha = pr.get("headRefOid")
    if not base_ref or not head_sha:
        return None
    comparison = self.gh.compare(base_ref, head_sha)
    if not comparison:
        return None
    base_commit = comparison.get("base_commit")
    merge_base_commit = comparison.get("merge_base_commit")
    if not isinstance(base_commit, dict) or not isinstance(merge_base_commit, dict):
        return None
    base_sha = base_commit.get("sha")
    merge_base_sha = merge_base_commit.get("sha")
    if not base_sha or not merge_base_sha:
        return None
    return bool(base_sha == merge_base_sha)


def _is_base_freshness_required(self, base_ref: str) -> bool:
    try:
        protection = self.gh.branch_protection(base_ref)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "branch_protection(%s) raised; failing closed to auto_merge.require_current_base=%s",
            base_ref,
            self.config.auto_merge.require_current_base,
            exc_info=True,
        )
        return self.config.auto_merge.require_current_base
    if isinstance(protection, dict):
        required_status_checks = protection.get("required_status_checks")
        if isinstance(required_status_checks, dict):
            strict = required_status_checks.get("strict")
            if isinstance(strict, bool):
                return strict
    return self.config.auto_merge.require_current_base


def _should_update_pr_branch(
    self,
    pr: dict[str, Any],
    base_current: bool | None | _BaseCurrentUnset = _BASE_CURRENT_UNSET,
) -> bool:
    mergequeue_label = self.config.auto_merge.mergequeue_label
    if mergequeue_label and mergequeue_label in label_names(pr):
        return False
    if isinstance(base_current, _BaseCurrentUnset):
        status = str(pr.get("mergeStateStatus") or "").upper()
        return status not in {"CLEAN", "UNSTABLE", "HAS_HOOKS"}
    return base_current is False


def _verify_synced_head(self, pr_number: int, old_head_sha: str | None) -> str | None:
    if not old_head_sha:
        return None
    pr = self.gh.pr_view(pr_number)
    if not pr:
        return None
    new_head_sha = pr.get("headRefOid")
    if not new_head_sha:
        return None
    if new_head_sha == old_head_sha:
        return new_head_sha

    commit_result = self.gh.commit(new_head_sha)
    if isinstance(commit_result, GitHubRunResult):
        commit = (
            commit_result.value
            if commit_result.ok and isinstance(commit_result.value, dict)
            else None
        )
    elif isinstance(commit_result, dict):
        commit = commit_result
    else:
        commit = None
    if not commit:
        return None

    parents = commit.get("parents") or []
    if len(parents) != 2:
        return None
    parent_shas = [str(p.get("sha")) for p in parents if isinstance(p, dict)]
    if old_head_sha not in parent_shas:
        return None

    committer = commit.get("committer") or {}
    if not isinstance(committer, dict):
        committer = {}
    commit_committer = commit.get("commit", {}).get("committer") or {}
    if not isinstance(commit_committer, dict):
        commit_committer = {}
    committer_login = committer.get("login")
    committer_name = commit_committer.get("name")
    if committer_login != "web-flow" or committer_name != "GitHub":
        return None

    return new_head_sha


def _is_merge_conflict(self, pr: dict[str, Any]) -> bool:
    return (
        str(pr.get("mergeable") or "").upper() == "CONFLICTING"
        or str(pr.get("mergeStateStatus") or "").upper() == "DIRTY"
    )


def _merge_train_head(self, prs: list[dict[str, Any]] | None = None) -> int | None:
    candidates = self._merge_train_candidates(prs=prs)
    return candidates[0][1] if candidates else None
