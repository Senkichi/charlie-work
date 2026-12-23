from __future__ import annotations

import logging
from typing import Any

from ci_fleet.github import GitHubError

from ..github_transport.request import GraphQLRequest
from ._send import send_graphql

logger = logging.getLogger(__name__)


def _issue_state_fields(chunk: list[int]) -> str:
    return " ".join(
        f"s_{n}: issueOrPullRequest(number: {n}) "
        f"{{ ... on Issue {{ number state }} ... on PullRequest {{ number state }} }}"
        for n in chunk
    )


def graphql_issue_states(
    transport: Any, issue_numbers: list[int], batch_size: int
) -> dict[int, bool]:
    if not issue_numbers:
        return {}

    owner, name = transport._repo_owner_name()
    states: dict[int, bool] = {}

    for i in range(0, len(issue_numbers), batch_size):
        chunk = issue_numbers[i : i + batch_size]
        query = (
            f"query($owner: String!, $name: String!) {{ "
            f"repository(owner: $owner, name: $name) {{ {_issue_state_fields(chunk)} }} "
            f"}}"
        )

        value, error = send_graphql(
            transport,
            GraphQLRequest.of(query, {"owner": owner, "name": name}, partial_ok=True),
        )
        if error is not None:
            data = value.get("data") if isinstance(value, dict) else None
            if not isinstance(data, dict) or not isinstance(data.get("repository"), dict):
                raise GitHubError(f"GraphQL query failed: {error}")
            logger.warning(
                "Batched issue-state query returned per-node errors; "
                "keeping the resolved aliases and leaving the unresolved "
                "numbers for scoped per-issue fallback: %s",
                error,
            )

        if not isinstance(value, dict):
            raise GitHubError("GraphQL query returned non-dict JSON")

        data = value.get("data")
        repo = data.get("repository") if isinstance(data, dict) else None
        if not isinstance(repo, dict):
            raise GitHubError("GraphQL response missing repository")

        for number in chunk:
            issue = repo.get(f"s_{number}")
            if not isinstance(issue, dict):
                continue
            raw_state = issue.get("state")
            if not isinstance(raw_state, str) or not raw_state:
                continue
            returned_number = issue.get("number")
            if returned_number is not None:
                number = int(returned_number)
            states[number] = raw_state.upper() == "OPEN"

    return states
