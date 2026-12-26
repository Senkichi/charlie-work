from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .github_capabilities.cross_repo_blockers import CrossRepoBlocker
from .github import (
    GitHubError,
    GitHubLike,
    get_github_issue_dependencies,
    parse_blockers,
)

logger = logging.getLogger(__name__)

MAX_REPORTED_CYCLES = 100

MAX_CYCLES_PER_COMPONENT = 25
MAX_COMPONENT_DFS_STEPS = 50_000


@dataclass(frozen=True)
class CycleEnumeration:
    cycles: list[list[int]]
    truncated: bool
    steps: int


@dataclass(frozen=True)
class BlockerCycleScan:
    cycles: list[list[int]]
    truncated: bool


def declared_blockers_by_issue(
    gh: GitHubLike, issues: list[dict[str, Any]]
) -> dict[int, set[int]]:
    numbers: list[int] = []
    body_by_number: dict[int, str] = {}
    for issue in issues:
        number = issue.get("number")
        if number is None:
            continue
        number = int(number)
        if number not in body_by_number:
            numbers.append(number)
            body_by_number[number] = issue.get("body") or ""
    if not numbers:
        return {}
    try:
        deps_by_number = gh.issue_dependencies(numbers)
    except (GitHubError, OSError, ValueError, TypeError):
        deps_by_number = {number: get_github_issue_dependencies(gh, number) for number in numbers}
    return {
        number: set(parse_blockers(body_by_number[number]))
        | {
            int(dep)
            for dep in deps_by_number.get(number) or []
            if not isinstance(dep, CrossRepoBlocker)
        }
        for number in numbers
    }


def open_blocker_edges(gh: GitHubLike, issues: list[dict[str, Any]]) -> dict[int, list[int]]:
    declared = declared_blockers_by_issue(gh, issues)
    all_blockers = sorted({b for targets in declared.values() for b in targets})
    open_targets = set(gh.are_issues_open(all_blockers)) if all_blockers else set()
    return {
        number: sorted(blocker for blocker in targets if blocker in open_targets)
        for number, targets in declared.items()
    }


def _strongly_connected_components(
    adjacency: Mapping[int, list[int]],
) -> list[list[int]]:
    visited: set[int] = set()
    finish_order: list[int] = []
    for root in adjacency:
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, iter(adjacency[root]))]
        while stack:
            node, successors = stack[-1]
            advanced = False
            for nxt in successors:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append((nxt, iter(adjacency[nxt])))
                    advanced = True
                    break
            if not advanced:
                stack.pop()
                finish_order.append(node)

    reversed_adjacency: dict[int, list[int]] = {node: [] for node in adjacency}
    for node, targets in adjacency.items():
        for target in targets:
            reversed_adjacency[target].append(node)

    components: list[list[int]] = []
    seen: set[int] = set()
    for root in reversed(finish_order):
        if root in seen:
            continue
        seen.add(root)
        component = [root]
        stack = [root]
        while stack:
            node = stack.pop()
            for predecessor in reversed_adjacency[node]:
                if predecessor not in seen:
                    seen.add(predecessor)
                    component.append(predecessor)
                    stack.append(predecessor)
        components.append(component)
    return components


def _is_cyclic_component(adjacency: Mapping[int, list[int]], component: list[int]) -> bool:
    return len(component) > 1 or component[0] in adjacency[component[0]]


def _component_cycles(
    adjacency: Mapping[int, list[int]],
    component: list[int],
    cycle_limit: int | None,
    step_budget: int | None,
) -> tuple[list[list[int]], bool, int]:
    members = set(component)
    found: list[list[int]] = []
    steps = 0
    exhausted = False
    for start in sorted(members):
        if exhausted:
            break
        path = [start]
        in_path = {start}
        stack = [iter(adjacency[start])]
        while stack:
            advanced = False
            for nxt in stack[-1]:
                steps += 1
                if (step_budget is not None and steps >= step_budget) or (
                    cycle_limit is not None and len(found) > cycle_limit
                ):
                    exhausted = True
                    break
                if nxt == start:
                    found.append(list(path))
                elif nxt > start and nxt in members and nxt not in in_path:
                    path.append(nxt)
                    in_path.add(nxt)
                    stack.append(iter(adjacency[nxt]))
                    advanced = True
                    break
            if exhausted:
                break
            if not advanced:
                stack.pop()
                in_path.discard(path.pop())
    truncated = exhausted or (cycle_limit is not None and len(found) > cycle_limit)
    if cycle_limit is not None:
        del found[cycle_limit:]
    return found, truncated, steps


def find_blocker_cycles(
    edges: Mapping[int, Iterable[int]],
    limit: int | None = None,
    *,
    component_cycle_limit: int | None = MAX_CYCLES_PER_COMPONENT,
    component_step_budget: int | None = MAX_COMPONENT_DFS_STEPS,
) -> CycleEnumeration:
    adjacency: dict[int, list[int]] = {}
    all_targets: set[int] = set()
    for node, targets in edges.items():
        deduped = sorted(set(targets))
        adjacency[node] = deduped
        all_targets.update(deduped)
    for target in all_targets:
        adjacency.setdefault(target, [])

    components = sorted(_strongly_connected_components(adjacency), key=min)

    cycles: list[list[int]] = []
    steps = 0
    truncated = False
    for index, component in enumerate(components):
        if len(component) == 1:
            (node,) = component
            if node in adjacency[node]:
                cycles.append([node])
        else:
            found, component_truncated, component_steps = _component_cycles(
                adjacency, component, component_cycle_limit, component_step_budget
            )
            cycles.extend(found)
            steps += component_steps
            truncated = truncated or component_truncated
        if limit is not None and len(cycles) >= limit:
            if len(cycles) > limit:
                truncated = True
            else:
                truncated = truncated or any(
                    _is_cyclic_component(adjacency, later) for later in components[index + 1 :]
                )
            break
    if limit is not None:
        del cycles[limit:]
    cycles.sort()
    return CycleEnumeration(cycles, truncated, steps)


def detect_open_blocker_cycles(gh: GitHubLike) -> BlockerCycleScan:
    try:
        open_issues = gh.issue_list(state="open")
        enumeration = find_blocker_cycles(
            open_blocker_edges(gh, open_issues), limit=MAX_REPORTED_CYCLES
        )
    except Exception:
        logger.warning("blocker-cycle scan failed; skipping cycle report", exc_info=True)
        return BlockerCycleScan([], False)
    reported = enumeration.cycles
    for cycle in reported:
        logger.warning(
            "blocker cycle detected among open issues: %s",
            " -> ".join(f"#{number}" for number in (*cycle, cycle[0])),
        )
    if enumeration.truncated:
        logger.warning(
            "blocker-cycle report truncated: enumeration stopped early after "
            "%d edge-expansions (per-pass cap %d, per-component cap %d, "
            "per-component DFS budget %d); reporting %d cycle(s), "
            "unreported cycles may remain",
            enumeration.steps,
            MAX_REPORTED_CYCLES,
            MAX_CYCLES_PER_COMPONENT,
            MAX_COMPONENT_DFS_STEPS,
            len(reported),
        )
    return BlockerCycleScan(reported, enumeration.truncated)
