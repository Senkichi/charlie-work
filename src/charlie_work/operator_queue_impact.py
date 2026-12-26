from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .config import OrchestratorConfig
from .github import GitHubError, GitHubLike, label_names, parse_blockers


@dataclass(frozen=True)
class OperatorQueueRootImpact:
    root_issue_number: int
    blocked_ready_issue_numbers: tuple[int, ...]


@dataclass(frozen=True)
class OperatorQueueImpact:
    roots: tuple[int, ...]
    blocked_ready_issue_numbers: tuple[int, ...]
    blocked_ready_count: int
    oldest_root_age_days: float | None
    observed: bool = True
    root_impacts: tuple[OperatorQueueRootImpact, ...] = field(default_factory=tuple)


def compute_operator_queue_impact(
    gh: GitHubLike,
    config: OrchestratorConfig,
    roots: set[int],
    *,
    oldest_root_age_days: float | None = None,
) -> OperatorQueueImpact:
    sorted_roots = tuple(sorted(roots))
    if not roots:
        return OperatorQueueImpact((), (), 0, oldest_root_age_days, observed=True)

    try:
        issues = gh.issue_list(state="open")
    except GitHubError:
        return OperatorQueueImpact(sorted_roots, (), 0, oldest_root_age_days, observed=False)
    if not issues:
        return OperatorQueueImpact(sorted_roots, (), 0, oldest_root_age_days, observed=False)

    ready_label = config.labels.ready
    dependents: dict[int, set[int]] = {}
    ready_numbers: set[int] = set()
    for issue in issues:
        number = issue.get("number")
        if number is None:
            continue
        number = int(number)
        if ready_label in label_names(issue):
            ready_numbers.add(number)
        for blocker in parse_blockers(issue.get("body") or ""):
            dependents.setdefault(blocker, set()).add(number)

    def reachable_dependents(root: int) -> set[int]:
        seen: set[int] = set()
        frontier: list[int] = [root]
        while frontier:
            current = frontier.pop()
            for dependent in dependents.get(current, ()):
                if dependent in seen or dependent in roots:
                    continue
                seen.add(dependent)
                frontier.append(dependent)
        return seen

    reached_by_root = {root: reachable_dependents(root) for root in sorted_roots}
    seen = set().union(*reached_by_root.values()) if reached_by_root else set()
    root_impacts = tuple(
        OperatorQueueRootImpact(root, tuple(sorted(reached & ready_numbers)))
        for root, reached in sorted(reached_by_root.items())
    )
    blocked_ready = tuple(sorted(seen & ready_numbers))
    return OperatorQueueImpact(
        sorted_roots,
        blocked_ready,
        len(blocked_ready),
        oldest_root_age_days,
        observed=True,
        root_impacts=root_impacts,
    )


_AGE_BUCKET_EDGES_DAYS: tuple[float, ...] = (1.0, 3.0, 7.0, 14.0, 30.0)

LOW_RATE_REMINDER_HOURS: float = 24.0


def age_bucket_label(age_days: float | None) -> str:
    if age_days is None:
        return "unknown"
    for edge in _AGE_BUCKET_EDGES_DAYS:
        if age_days < edge:
            return f"<{edge:g}d"
    return f">={_AGE_BUCKET_EDGES_DAYS[-1]:g}d"


def operator_queue_impact_signature(
    *,
    root_issue_numbers: list[int] | tuple[int, ...],
    over_threshold: bool,
    age_bucket: str,
) -> dict[str, Any]:
    return {
        "root_issue_numbers": sorted(root_issue_numbers),
        "over_threshold": over_threshold,
        "age_bucket": age_bucket,
    }


def should_fire_operator_queue_impact(
    baseline: dict[str, Any] | None,
    current: dict[str, Any],
    *,
    now: datetime,
    qualifies: bool = True,
    reminder_hours: float = LOW_RATE_REMINDER_HOURS,
) -> bool:
    if baseline is None:
        return qualifies
    if current["root_issue_numbers"] != baseline.get("root_issue_numbers"):
        return qualifies
    if current["over_threshold"] != baseline.get("over_threshold"):
        return True
    if current["age_bucket"] != baseline.get("age_bucket"):
        return True
    if not current["over_threshold"]:
        return False
    alerted_at = baseline.get("alerted_at")
    if not alerted_at:
        return True
    try:
        alerted_dt = datetime.fromisoformat(str(alerted_at).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return True
    return (now - alerted_dt).total_seconds() >= reminder_hours * 3600.0
