from __future__ import annotations

import logging
import re
import subprocess
from typing import Any

from ci_fleet.github import GitHubError

from . import _field_list_stamp as stamp
from ._base import CapabilityCollaborator
from ._field_probes import field_list_probes, probe_verdict
from .circuit_breaker_transport import (
    circuit_breaker_open_message,
    circuit_breaker_state_path,
    note_circuit_breaker_result,
)
from .cross_repo_blockers import CrossRepoBlocker, make_blocker
from ..github_transport.capability import capability_name, capability_scope
from ._send import read_json, send, send_graphql
from .graphql_issue_states import graphql_issue_states
from ..github_transport.json_read import JsonRead
from ..github_transport.request import GraphQLRequest, RestRequest
from ..subprocess_runner import no_console_window_kwargs

logger = logging.getLogger(__name__)

_DEFAULT_GH_MAX_RETRIES = 3
_DEFAULT_GH_RETRY_BASE_SECONDS = 1.0
_DEFAULT_GH_TIMEOUT_SECONDS = 30.0

_DEFAULT_GH_LONG_CALL_TIMEOUT_SECONDS = 120.0

_GRAPHQL_BATCH_SIZE = 50

_GRAPHQL_BLOCKED_BY_FIRST = 50

_GIT_REMOTE_URL_RE = re.compile(
    r"[:/](?P<owner>[^/\s]+)/(?P<name>[^/\s]+?)(?:\.git)?$",
    re.IGNORECASE,
)


def _parse_git_remote_url(url: str) -> tuple[str, str] | None:
    url = url.strip()
    match = _GIT_REMOTE_URL_RE.search(url)
    if not match:
        return None
    owner = match.group("owner").strip()
    name = match.group("name").strip()
    if not owner or not name:
        return None
    return owner, name


RECONCILE_PR_FIELDS = "number,title,url,headRefName,baseRefName,body,state,labels,isCrossRepository,headRefOid,closedAt"
RECONCILE_ISSUE_FIELDS = "number,title,url,body,labels,state"

PR_STATUS_CHECK_ROLLUP_FIELDS = "statusCheckRollup"


def _scoped_execute(collab: Any, probe: Any, owner: str, name: str) -> Any:
    with capability_scope(capability_name(collab)):
        return probe.execute(collab._transport_v2, owner, name)


class Transport(CapabilityCollaborator):
    def _max_retries(self) -> int:
        if self.runtime is not None:
            return self.runtime.gh_max_retries
        return _DEFAULT_GH_MAX_RETRIES

    def _retry_base_seconds(self) -> float:
        if self.runtime is not None:
            return self.runtime.gh_retry_base_seconds
        return _DEFAULT_GH_RETRY_BASE_SECONDS

    def _timeout_seconds(self) -> float:
        if self.runtime is not None:
            return self.runtime.gh_timeout_seconds
        return _DEFAULT_GH_TIMEOUT_SECONDS

    def _long_call_timeout_seconds(self) -> float:
        if self.runtime is not None:
            return self.runtime.gh_long_call_timeout_seconds
        return _DEFAULT_GH_LONG_CALL_TIMEOUT_SECONDS

    def _circuit_breaker_allow_call(self) -> bool:
        return self._circuit_breaker_state.allow_call()

    def _circuit_breaker_open_message(self, command: list[str]) -> str:
        return circuit_breaker_open_message(self._circuit_breaker_state, command)

    def _circuit_breaker_note_result(
        self, *, error: str | None = None, timed_out: bool = False
    ) -> None:
        note_circuit_breaker_result(
            self._circuit_breaker_state,
            circuit_breaker_state_path(self.runtime, self.repo_root),
            error=error,
            timed_out=timed_out,
        )

    def reset_circuit_breaker(self) -> None:
        self._circuit_breaker_state.reset()

    def _normalize_rest_pr(self, pr: dict[str, Any]) -> dict[str, Any]:
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        base_repo = (base.get("repo") or {}).get("full_name")
        if head_repo is None or base_repo is None:
            is_cross_repository: bool | None = None
        else:
            is_cross_repository = head_repo != base_repo
        return {
            "number": pr.get("number"),
            "title": pr.get("title"),
            "body": pr.get("body"),
            "headRefName": head.get("ref"),
            "isCrossRepository": is_cross_repository,
            "state": "MERGED",
            "headRefOid": head.get("sha"),
            "mergeCommitOid": pr.get("merge_commit_sha"),
            "mergedAt": pr.get("merged_at"),
        }

    def _list_json(self, read: JsonRead, *, kind: str) -> list[dict[str, Any]]:
        limit = read.limit
        result = read_json(self, read)
        items = result if isinstance(result, list) else []
        if len(items) >= limit:
            logger.warning(
                "GitHub returned %d %s, matching the page limit (%d); "
                "further items may be truncated",
                len(items),
                kind,
                limit,
            )
        return items

    def validate_field_lists(self) -> None:
        from ..config import ConfigError

        try:
            owner, name = self._repo_owner_name()
        except GitHubError as exc:
            logger.warning("Skipping gh field-list validation this pass: %s", exc)
            return

        probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)
        slug = f"{owner}/{name}"
        digest = stamp.digest_of(probes, slug)
        state_dir = circuit_breaker_state_path(self.runtime, self.repo_root).parent
        if stamp.is_fresh(state_dir, slug, digest):
            return

        clean = True
        for constant, fields, probe in probes:
            outcome = (
                send(self, probe)
                if isinstance(probe, RestRequest)
                else _scoped_execute(self, probe, owner, name)
            )
            verdict = probe_verdict(outcome)
            if verdict.skip:
                logger.warning(
                    "Could not validate field list %s due to a transport-class failure; "
                    "skipping remaining field-list validation this pass: %s",
                    constant,
                    verdict.detail,
                )
                return
            if verdict.rejected is not None:
                missing = [f for f in fields.split(",") if f in verdict.rejected] or list(
                    verdict.rejected
                )
                raise ConfigError(
                    f"GitHub does not support field(s) for {constant}: {', '.join(missing)}"
                )
            if verdict.detail:
                clean = False
                logger.warning(
                    "Could not validate field list %s (inconclusive probe); skipping it: %s",
                    constant,
                    verdict.detail,
                )
        if clean:
            stamp.record(state_dir, slug, digest)

    def _repo_owner_name(self) -> tuple[str, str]:
        cache_key = ("_repo_owner_name",)
        cached = self._list_cache.get(cache_key)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached

        try:
            result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **no_console_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubError(f"Unable to read git remote origin: {exc}") from exc

        if result.returncode != 0:
            raise GitHubError(
                f"git remote get-url origin failed: "
                f"{(result.stderr or '').strip() or result.returncode}"
            )

        parsed = _parse_git_remote_url(result.stdout.strip())
        if parsed is None:
            raise GitHubError(
                f"Unable to parse owner/name from git remote: {result.stdout.strip()[:200]}"
            )

        self._list_cache[cache_key] = parsed
        return parsed

    def _graphql_query(self, query: str) -> dict[str, Any]:
        owner, name = self._repo_owner_name()
        value, error = send_graphql(self, GraphQLRequest.of(query, {"owner": owner, "name": name}))
        if error is not None:
            raise GitHubError(f"GraphQL query failed: {error}")

        if not isinstance(value, dict):
            raise GitHubError("GraphQL query returned non-dict JSON")

        if value.get("data") is None and value.get("errors"):
            errors = value.get("errors")
            if isinstance(errors, list):
                messages = [str(e.get("message", e)) for e in errors]
                raise GitHubError("; ".join(messages))
            raise GitHubError(str(errors))

        return value

    def _graphql_issue_states(self, issue_numbers: list[int]) -> dict[int, bool]:
        return graphql_issue_states(self, issue_numbers, _GRAPHQL_BATCH_SIZE)

    def _graphql_issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]:
        if not issue_numbers:
            return {}

        owner, name = self._repo_owner_name()
        deps_by_number: dict[int, list[int]] = {}

        for i in range(0, len(issue_numbers), _GRAPHQL_BATCH_SIZE):
            chunk = issue_numbers[i : i + _GRAPHQL_BATCH_SIZE]
            fields = " ".join(
                f"i_{n}: issue(number: {n}) {{ "
                f"number "
                f"blockedBy(first: {_GRAPHQL_BLOCKED_BY_FIRST}) {{ "
                f"nodes {{ number state repository {{ nameWithOwner }} }} "
                f"pageInfo {{ hasNextPage }} "
                f"}} "
                f"}}"
                for n in chunk
            )
            query = (
                f"query($owner: String!, $name: String!) {{ "
                f"repository(owner: $owner, name: $name) {{ {fields} }} "
                f"}}"
            )

            data = self._graphql_query(query).get("data", {})
            repo = data.get("repository", {})
            if not isinstance(repo, dict):
                raise GitHubError("GraphQL response missing repository")

            for number in chunk:
                alias = f"i_{number}"
                issue = repo.get(alias)
                if not isinstance(issue, dict):
                    deps_by_number[number] = []
                    self._list_cache[("issue_dependencies", number)] = []
                    continue

                returned_number = issue.get("number")
                if returned_number is not None:
                    number = int(returned_number)

                blocked_by: list[int] = []
                blocked_by_conn = issue.get("blockedBy")
                if isinstance(blocked_by_conn, dict):
                    if blocked_by_conn.get("pageInfo", {}).get("hasNextPage"):
                        logger.warning(
                            "Issue #%d has more than %d blockedBy entries; "
                            "only the first page was fetched",
                            number,
                            _GRAPHQL_BLOCKED_BY_FIRST,
                        )
                    for node in blocked_by_conn.get("nodes") or []:
                        if isinstance(node, dict):
                            blocker_number = node.get("number")
                            if blocker_number is not None:
                                repo_info = node.get("repository")
                                node_repo = (
                                    repo_info.get("nameWithOwner")
                                    if isinstance(repo_info, dict)
                                    else None
                                )
                                blocker = make_blocker(
                                    int(blocker_number), node_repo, f"{owner}/{name}"
                                )
                                blocked_by.append(blocker)
                                state = str(node.get("state") or "").upper()
                                if isinstance(blocker, CrossRepoBlocker):
                                    if state in ("OPEN", "CLOSED"):
                                        self._list_cache[
                                            ("issue_open", blocker.repo, int(blocker))
                                        ] = state == "OPEN"
                                else:
                                    self._list_cache[("issue_open", int(blocker_number))] = (
                                        state == "OPEN"
                                    )

                deps_by_number[number] = blocked_by
                self._list_cache[("issue_dependencies", number)] = blocked_by

        return deps_by_number
