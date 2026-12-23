from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .issue_linking import iter_unnegated_closing_keyword_matches


@dataclass(frozen=True)
class UnexpectedClosingReference:
    issue_number: int
    source: str
    matched_text: str


def exclude_base_reachable_commits(
    commits: Sequence[Mapping[str, Any]],
    *,
    merge_base_sha: str,
) -> list[Mapping[str, Any]]:
    by_sha: dict[str, Mapping[str, Any]] = {}
    for commit in commits:
        sha = commit.get("sha")
        if isinstance(sha, str) and sha:
            by_sha[sha] = commit

    reachable_from_base: set[str] = set()
    stack = [merge_base_sha]
    while stack:
        sha = stack.pop()
        if sha in reachable_from_base:
            continue
        commit = by_sha.get(sha)
        if commit is None:
            continue
        reachable_from_base.add(sha)
        for parent in commit.get("parents") or []:
            if isinstance(parent, Mapping):
                parent_sha = parent.get("sha")
                if isinstance(parent_sha, str) and parent_sha:
                    stack.append(parent_sha)

    return [c for c in commits if c.get("sha") not in reachable_from_base]


def find_unexpected_closing_references(
    *,
    pr_body: str,
    commit_messages: Sequence[str],
    intended_issue_number: int | None,
) -> list[UnexpectedClosingReference]:
    findings: list[UnexpectedClosingReference] = []

    for match in iter_unnegated_closing_keyword_matches(pr_body):
        issue_number = int(match.group(1))
        if issue_number != intended_issue_number:
            findings.append(
                UnexpectedClosingReference(
                    issue_number=issue_number,
                    source="pr body",
                    matched_text=match.group(0),
                )
            )

    for index, message in enumerate(commit_messages):
        for match in iter_unnegated_closing_keyword_matches(message):
            issue_number = int(match.group(1))
            if issue_number != intended_issue_number:
                findings.append(
                    UnexpectedClosingReference(
                        issue_number=issue_number,
                        source=f"commit #{index + 1}",
                        matched_text=match.group(0),
                    )
                )

    return findings
