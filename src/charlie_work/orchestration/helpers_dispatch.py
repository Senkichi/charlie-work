from __future__ import annotations

from typing import Any

from charlie_work import issue_priority


def _sort_by_dependency_depth(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not candidates:
        return []

    ready_issues = self.gh.issue_list(
        labels=[self.config.labels.ready],
        state="OPEN",
    )

    blocker_to_dependents: dict[int, list[int]] = {}

    for issue in ready_issues:
        issue_number = int(issue["number"])
        declared_blockers, open_blockers = self._get_open_blockers(issue)

        if not open_blockers:
            continue

        for blocker in declared_blockers:
            if blocker not in blocker_to_dependents:
                blocker_to_dependents[blocker] = []
            blocker_to_dependents[blocker].append(issue_number)

    out_degree: dict[int, int] = {}
    for issue in candidates:
        issue_number = int(issue["number"])
        out_degree[issue_number] = len(blocker_to_dependents.get(issue_number, []))

    def sort_key(issue: dict[str, Any]) -> tuple[int, str]:
        issue_number = int(issue["number"])
        degree = -out_degree.get(issue_number, 0)
        created_at = issue.get("createdAt", "9999-12-31T23:59:59Z")
        return (degree, created_at)

    return sorted(candidates, key=sort_key)


def _sort_by_dispatch_order(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if self.config.dispatch.order == "newest":
        return sorted(
            candidates,
            key=lambda issue: issue.get("createdAt", ""),
            reverse=True,
        )
    else:
        return sorted(
            candidates,
            key=lambda issue: issue.get("createdAt", ""),
            reverse=False,
        )


def _sort_review_queue_by_dependency_depth(
    self, queue: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    import logging

    logger = logging.getLogger(__name__)
    if not queue:
        return queue

    try:
        ready_issues = self.gh.issue_list(
            labels=[self.config.labels.ready],
            state="OPEN",
        )
        blocker_to_dependents: dict[int, list[int]] = {}
        for issue in ready_issues:
            issue_number = int(issue["number"])
            declared_blockers, open_blockers = self._get_open_blockers(issue)
            if not open_blockers:
                continue
            for blocker in declared_blockers:
                blocker_to_dependents.setdefault(blocker, []).append(issue_number)

        def sort_key(entry: dict[str, Any]) -> tuple[int, int]:
            return (
                -len(blocker_to_dependents.get(entry["issue"], [])),
                entry["pr"],
            )

        return sorted(queue, key=sort_key)
    except Exception:
        logger.warning(
            "Dependency depth sort failed; returning unsorted review queue",
            exc_info=True,
        )
        return queue


def _filter_blocked_issues(
    self, candidates: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[int, list[int]], dict[int, list[int]]]:
    blocked_issues: dict[int, list[int]] = {}
    open_blockers_by_issue: dict[int, list[int]] = {}
    for issue in candidates:
        issue_number = int(issue["number"])
        declared_blockers, open_blockers = self._get_open_blockers(issue)
        if open_blockers:
            blocked_issues[issue_number] = declared_blockers
            open_blockers_by_issue[issue_number] = open_blockers

    filtered_candidates = [
        issue for issue in candidates if int(issue["number"]) not in blocked_issues
    ]
    return filtered_candidates, blocked_issues, open_blockers_by_issue


def _order_dispatch_candidates(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if self.config.dispatch.order == "newest":
        ordered = self._sort_by_dispatch_order(candidates)
    else:
        ordered = self._sort_by_dependency_depth(candidates)
    return issue_priority.order_by_priority(ordered, self.config.labels.priority_prefix)
