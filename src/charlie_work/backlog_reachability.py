from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import charlie_work.host_routing as host_routing

from .ci_findings import _parse_iso_ts
from .config import OrchestratorConfig
from .fleet_registry import managed_repo_names
from .github_capabilities.cross_repo_blockers import CrossRepoBlocker, blocker_ref
from .github import (
    GitHubError,
    GitHubLike,
    get_github_issue_dependencies,
    issue_numbers_mentioned_by_pr,
    label_names,
    parse_blockers,
)
from .issue_linking import linked_issue_number
from .state import load_state_locked


def _get_open_blockers_for_issue(
    gh: GitHubLike, issue: dict[str, Any]
) -> tuple[list[int], list[int]]:
    logger = logging.getLogger(__name__)
    issue_number = int(issue["number"])
    body = issue.get("body", "")
    body_blockers = parse_blockers(body)
    gh_blockers = get_github_issue_dependencies(gh, issue_number)
    all_blockers = sorted(set(body_blockers + gh_blockers))
    if not all_blockers:
        return [], []
    open_blockers = gh.are_issues_open(all_blockers)
    if issue_number in open_blockers:
        logger.warning(
            f"Issue #{issue_number} has self-referencing blocker declaration - ignoring"
        )
        open_blockers.discard(issue_number)
        all_blockers.remove(issue_number)
    return sorted(all_blockers), sorted(open_blockers)


def classify_backlog_reachability(
    gh: GitHubLike,
    config: OrchestratorConfig,
    operator_claimed: set[int] | None = None,
    *,
    ready_open_count: int | None = None,
    mention_covered: dict[int, list[int]] | None = None,
) -> dict[str, Any]:
    reachability: dict[str, Any] = {
        "observed": False,
        "consistent": None,
        "open_total": 0,
        "dispatchable": 0,
        "parked_unready": 0,
        "missing_ready": 0,
        "terminal_label": 0,
        "active_label": 0,
        "other_host": 0,
        "operator_claimed": 0,
        "blocked_by_open_dependency": 0,
        "dependency_root_blockers": [],
        "mention_covered_awaiting_operator": 0,
        "unidentified": 0,
        "unreachable_examples": {},
        "mention_covered_prs": {},
    }

    issues = gh.issue_list(state="open")
    if not issues:
        return reachability

    claimed = operator_claimed or set()
    covered = mention_covered or {}
    parked_labels = frozenset(config.heartbeat.stale_mention_parked_labels)
    covered_prs: dict[int, list[int]] = {}
    ready_seen = 0
    examples: dict[str, list[int]] = {}
    blocked_by_dep: set[int] = set()
    open_blockers_of_blocked: set[int] = set()
    for issue in issues:
        number = issue.get("number")
        if number is None:
            reachability["unidentified"] += 1
            continue
        number = int(number)
        names = label_names(issue)
        if config.labels.ready not in names:
            if names & parked_labels:
                reason = "parked_unready"
            else:
                reason = "missing_ready"
        else:
            ready_seen += 1
            if names & config.labels.terminal:
                reason = "terminal_label"
            elif names & config.labels.active:
                reason = "active_label"
            elif not host_routing.owned_here(names, config):
                reason = "other_host"
            elif number in claimed:
                reason = "operator_claimed"
            else:
                if number in covered:
                    reason = "mention_covered_awaiting_operator"
                    covered_prs[number] = sorted(covered[number])
                else:
                    _declared, open_blockers = _get_open_blockers_for_issue(gh, issue)
                    if open_blockers:
                        reason = "blocked_by_open_dependency"
                        blocked_by_dep.add(number)
                        open_blockers_of_blocked.update(open_blockers)
                    else:
                        reason = "dispatchable"
        reachability[reason] += 1
        if reason != "dispatchable":
            bucket = examples.setdefault(reason, [])
            if len(bucket) < 5:
                bucket.append(number)

    reachability["observed"] = True
    reachability["open_total"] = len(issues)
    reachability["unreachable_examples"] = {k: sorted(v) for k, v in sorted(examples.items())}
    reachability["mention_covered_prs"] = {k: v for k, v in sorted(covered_prs.items())}
    open_by_number = {
        int(issue["number"]): issue for issue in issues if issue.get("number") is not None
    }
    reachability["dependency_root_blockers"] = [
        {"number": blocker_ref(n), "updated_at": None}
        if isinstance(n, CrossRepoBlocker)
        else {"number": n, "updated_at": open_by_number.get(n, {}).get("updatedAt")}
        for n in sorted(open_blockers_of_blocked - blocked_by_dep)
    ]
    if ready_open_count is not None:
        reachability["consistent"] = ready_seen >= ready_open_count
    return reachability


def mention_scan_repo_context(
    gh: GitHubLike,
    repo_root: Path,
    fleet_dir_override: str | None,
) -> tuple[str | None, frozenset[str]]:
    try:
        current_repo = gh.name_with_owner() or None
    except Exception:
        current_repo = None
    dispatching_name = current_repo.rsplit("/", 1)[-1] if current_repo else repo_root.name
    other_repo_names = frozenset(
        name
        for name in managed_repo_names(fleet_dir_override)
        if name.lower() != dispatching_name.lower()
    )
    return current_repo, other_repo_names


def scan_merged_pr_references(
    issues: list[dict[str, Any]],
    merged_prs: list[dict[str, Any]],
    branch_prefix: str,
    *,
    current_repo: str | None = None,
    other_repo_names: Iterable[str] = (),
) -> tuple[
    set[int],
    set[int],
    set[int],
    dict[int, list[int]],
    dict[int, list[dict[str, Any]]],
]:
    ready_issue_numbers = {int(issue["number"]) for issue in issues}
    created_at_by_number = {
        int(issue["number"]): created
        for issue in issues
        if issue.get("number") is not None
        and isinstance((created := issue.get("createdAt") or issue.get("created_at")), str)
    }
    bound: set[int] = set()
    bound_pr_numbers: set[int] = set()
    mention_only: set[int] = set()
    mention_prs: dict[int, list[int]] = {}
    mention_details: dict[int, list[dict[str, Any]]] = {}
    for pr in merged_prs:
        if str(pr.get("state") or "").upper() != "MERGED":
            continue
        pr_number = int(pr["number"])
        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=branch_prefix,
        )
        if issue_number is not None and issue_number in ready_issue_numbers:
            bound.add(issue_number)
            bound_pr_numbers.add(pr_number)
        if pr.get("isCrossRepository") is False:
            pr_merged_at_raw = pr.get("mergedAt") or pr.get("merged_at")
            for mentioned in issue_numbers_mentioned_by_pr(
                pr,
                current_repo=current_repo,
                other_repo_names=other_repo_names,
            ):
                if mentioned not in ready_issue_numbers:
                    continue
                issue_created = _parse_iso_ts(created_at_by_number.get(mentioned) or "")
                pr_merged = (
                    _parse_iso_ts(pr_merged_at_raw) if isinstance(pr_merged_at_raw, str) else None
                )
                timestamp_unknown = issue_created is None or pr_merged is None
                if not timestamp_unknown and pr_merged < issue_created:
                    continue
                mention_only.add(mentioned)
                mention_prs.setdefault(mentioned, []).append(pr_number)
                mention_details.setdefault(mentioned, []).append(
                    {
                        "number": pr_number,
                        "merged_at": pr_merged_at_raw,
                        "merged_at_unknown": timestamp_unknown,
                    }
                )
    mention_only -= bound
    for bound_issue in bound:
        mention_prs.pop(bound_issue, None)
        mention_details.pop(bound_issue, None)
    mention_pr_numbers_by_issue = {
        issue_number: sorted(pr_numbers)
        for issue_number, pr_numbers in sorted(mention_prs.items())
    }
    mention_pr_details_by_issue = {
        issue_number: sorted(details, key=lambda d: d["number"])
        for issue_number, details in sorted(mention_details.items())
    }
    return (
        bound,
        mention_only,
        bound_pr_numbers,
        mention_pr_numbers_by_issue,
        mention_pr_details_by_issue,
    )


def compute_mention_coverage_map(
    issues: list[dict[str, Any]],
    resolved_merged_prs: list[dict[str, Any]],
    app: Any,
) -> dict[int, list[int]]:
    if not issues or not resolved_merged_prs:
        return {}
    _bound, mention_only, _bound_pr_numbers, mention_pr_numbers_by_issue, _details = (
        app._merged_pr_referenced_issue_numbers(issues, resolved_merged_prs)
    )
    if not mention_only:
        return {}
    state = load_state_locked(app.paths.state_file)
    already_flagged = {
        int(num)
        for num, entry in state.get("issues", {}).items()
        if isinstance(entry, dict) and entry.get("merged_pr_mention_flagged_at")
    }
    rearmed, _ = app._mention_rearmed_issue_numbers(mention_only, issues, state, already_flagged)
    excluded = mention_only - rearmed
    return {
        issue_number: mention_pr_numbers_by_issue.get(issue_number, [])
        for issue_number in sorted(excluded)
    }


def fetch_merged_prs_fail_open(gh: GitHubLike) -> list[dict[str, Any]]:
    try:
        return gh.merged_pr_list()
    except GitHubError:
        return []


def resolve_dispatch_mention_coverage(
    issues: list[dict[str, Any]],
    merged_prs_outcome: Any,
    gh: GitHubLike,
    app: Any,
) -> tuple[dict[int, list[int]], list[dict[str, Any]] | None]:
    if not issues:
        return {}, None
    if merged_prs_outcome is not None and merged_prs_outcome.called:
        if merged_prs_outcome.error is not None:
            return {}, None
        return compute_mention_coverage_map(issues, merged_prs_outcome.items, app), None
    try:
        fetched = gh.merged_pr_list()
    except GitHubError:
        return {}, None
    return compute_mention_coverage_map(issues, fetched, app), fetched


@dataclass(frozen=True)
class _MergedPRListOutcome:
    items: list[dict[str, Any]] = field(default_factory=list)
    error: GitHubError | None = None
    called: bool = False
