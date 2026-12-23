from __future__ import annotations

import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from .. import layout
from ..github_transport.json_read import JsonRead
from ..github_transport.outcome import Response
from ..github_transport.request import RestRequest
from ..outbound_body_guard import (
    OutboundBodyGuardError,
    check_outbound_write,
)
from ._base import CapabilityCollaborator, GitHubRunResult, _LIST_LIMIT
from ._outcome import failure_text, is_success, number_from_response
from ._send import read_json, send, send_text
from .issue_list_rest import (
    emit_fallback,
    fetch_open_issues,
    filter_by_labels,
    rest_issue_list_enabled,
)
from .circuit_breaker_transport import circuit_breaker_state_path
from .cross_repo_blockers import CrossRepoBlocker, make_blocker, repo_from_repository_url
from .unresolved_issue_baseline import settle_reported
from ..instrumentation import log_event

if TYPE_CHECKING:
    from charlie_work.github import GitHub, GitHubLike

logger = logging.getLogger(__name__)

ISSUE_LIST_FIELDS = "number,title,url,body,labels,author,createdAt,updatedAt,state"
ISSUE_VIEW_FIELDS = (
    "number,title,url,body,labels,assignees,author,comments,createdAt,updatedAt,state"
)

_MAX_ISSUE_STATE_WORKERS = 8


def _current_repo_slug(gh: Any) -> str | None:
    try:
        owner, name = gh._repo_owner_name()
    except (AttributeError, GitHubError, TypeError, ValueError):
        return None
    return f"{owner}/{name}"


def get_github_issue_dependencies(gh: GitHubLike, issue_number: int) -> list[int]:
    cache = getattr(gh, "_list_cache", None)
    cache_key = ("issue_dependencies", issue_number)
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    result = gh.run(
        [
            "api",
            f"repos/{{owner}}/{{repo}}/issues/{issue_number}/dependencies/blocked_by",
        ],
        json_output=True,
        allow_failure=True,
    )

    if isinstance(result, GitHubRunResult):
        if not result.ok:
            logger.warning(
                "GitHub dependencies API failed for issue #%d: %s - treating as no dependencies",
                issue_number,
                result.error,
            )
            return []
        value = result.value
    else:
        value = result

    if value is None:
        logger.warning(
            "GitHub dependencies API returned None for issue #%d - treating as no dependencies",
            issue_number,
        )
        return []
    elif isinstance(value, dict):
        if cache is not None:
            cache[cache_key] = []
        return []
    elif isinstance(value, list):
        current_repo: str | None = None
        current_repo_resolved = False
        deps: list[int] = []
        for dep in value:
            if not isinstance(dep, dict) or not dep.get("number"):
                continue
            dep_repo = repo_from_repository_url(dep.get("repository_url"))
            if dep_repo and not current_repo_resolved:
                current_repo = _current_repo_slug(gh)
                current_repo_resolved = True
            deps.append(make_blocker(int(dep["number"]), dep_repo, current_repo))
        if cache is not None:
            cache[cache_key] = deps
        return deps
    else:
        logger.warning(
            "GitHub dependencies API returned unexpected type %s for issue #%d - treating as no dependencies",
            type(value),
            issue_number,
        )
        return []


@runtime_checkable
class IssuesLike(Protocol):
    def close_issue(self, number: int) -> bool: ...

    def issue_view(self, number: int, *, fields: str | None = None) -> dict[str, Any]: ...

    def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]: ...

    def issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]: ...

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]: ...

    def create_issue(self, title: str, body: str, labels: Sequence[str] = ()) -> int | None: ...

    def edit_issue_body(self, number: int, body: str) -> bool: ...


class Issues(CapabilityCollaborator):
    def __init__(self, owner: GitHub) -> None:
        super().__init__(owner)
        self._partial_fallback_reported: set[int] = set()

    def issue_list(self, labels=None, state=None) -> list[dict[str, Any]]:
        if isinstance(labels, str):
            label_tuple = (labels,)
        elif labels is None:
            label_tuple = ()
        else:
            label_tuple = tuple(labels)
        effective_state = state or "open"
        cache_key = ("issue_list", effective_state, label_tuple)
        cached = self._list_cache.get(cache_key)
        if cached is not None:
            return cached

        label_str = ", ".join(label_tuple) if label_tuple else "all"
        if effective_state == "open" and rest_issue_list_enabled():
            base_key = ("issue_list", "open", ())
            failed_key = ("issue_list", "open", "rest_failed")
            all_open = self._list_cache.get(base_key)
            if all_open is None and failed_key not in self._list_cache:
                try:
                    all_open = fetch_open_issues(self)
                except GitHubError as exc:
                    logger.warning("REST open-issue list failed, using GraphQL: %s", exc)
                    emit_fallback(self, exc)
                    self._list_cache[failed_key] = True
                else:
                    self._list_cache[base_key] = all_open
            if all_open is not None:
                result = filter_by_labels(all_open, label_tuple)
                if label_tuple and len(result) >= _LIST_LIMIT:
                    logger.warning(
                        "GitHub returned %d issues (labels=%s), matching the page limit "
                        "(%d); further items may be truncated",
                        len(result),
                        label_str,
                        _LIST_LIMIT,
                    )
                    result = result[:_LIST_LIMIT]
                self._list_cache[cache_key] = result
                return result
        read = JsonRead(
            "issue",
            "list",
            ISSUE_LIST_FIELDS,
            state=effective_state,
            labels=label_tuple,
            limit=_LIST_LIMIT,
            long_call=True,
        )
        result = self._list_json(
            read,
            kind=f"issues (labels={label_str}, state={effective_state})",
        )
        self._list_cache[cache_key] = result
        return result

    def issue_view(self, number: int, *, fields: str | None = None) -> dict[str, Any]:
        result = read_json(
            self, JsonRead("issue", "view", fields or ISSUE_VIEW_FIELDS, number=number)
        )
        return result if isinstance(result, dict) else {}

    def close_issue(self, number: int) -> bool:
        try:
            send_text(
                self,
                RestRequest.of(
                    "PATCH", f"repos/{{owner}}/{{repo}}/issues/{number}", body={"state": "closed"}
                ),
            )
            return True
        except GitHubError:
            return False

    def _foreign_blocker_is_open(self, blocker: CrossRepoBlocker) -> bool:
        cache_key = ("issue_open", blocker.repo, int(blocker))
        cached = self._list_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            result = self.run(
                ["api", f"repos/{blocker.repo}/issues/{int(blocker)}"],
                json_output=True,
                allow_failure=True,
            )
        except (GitHubError, OSError, ValueError, TypeError):
            logger.warning("Cross-repo blocker %r lookup raised - treating as open", blocker)
            return True
        value = result.value if isinstance(result, GitHubRunResult) else result
        state = str(value.get("state") or "").upper() if isinstance(value, dict) else ""
        if state not in ("OPEN", "CLOSED"):
            logger.warning("Cross-repo blocker %r state unresolved - treating as open", blocker)
            return True
        is_open = state == "OPEN"
        self._list_cache[cache_key] = is_open
        return is_open

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
        if not issue_numbers:
            return set()

        open_issues: set[int] = set()
        uncached: list[int] = []
        for number in issue_numbers:
            if isinstance(number, CrossRepoBlocker):
                if self._foreign_blocker_is_open(number):
                    open_issues.add(number)
                continue
            cached = self._list_cache.get(("issue_open", number))
            if cached is None:
                uncached.append(number)
            elif cached:
                open_issues.add(number)

        if uncached:
            states: dict[int, bool] = {}
            batch_failed = False
            try:
                states = self._graphql_issue_states(uncached)
            except (GitHubError, OSError, ValueError, TypeError):
                batch_failed = True
                logger.warning(
                    "Batched issue state query failed, falling back to per-issue view",
                    exc_info=True,
                )

            for number, is_open in states.items():
                self._list_cache[("issue_open", number)] = is_open
                if is_open:
                    open_issues.add(number)

            unresolved = [number for number in uncached if number not in states]
            fresh: frozenset[int] = frozenset()
            if not batch_failed:
                state_path = circuit_breaker_state_path(self.runtime, self.repo_root)
                durable_fresh = settle_reported(
                    layout.issue_state_unresolved_path(state_path.parent),
                    resolved=states,
                    unresolved=unresolved,
                )
                fresh = (
                    durable_fresh
                    if durable_fresh is not None
                    else frozenset(unresolved) - self._partial_fallback_reported
                )
                self._partial_fallback_reported.difference_update(states)
                self._partial_fallback_reported.update(unresolved)
            if unresolved:
                if not batch_failed:
                    logger.warning(
                        "Batched issue state query did not resolve %d issue "
                        "number(s) (%s); falling back to per-issue view for "
                        "just those",
                        len(unresolved),
                        unresolved,
                    )
                    if fresh:
                        # write-gate-exempt(issue=1933): GitHub client layer has no WriteGate; lock-free telemetry
                        log_event(
                            circuit_breaker_state_path(self.runtime, self.repo_root),
                            "github_issue_state_partial_fallback",
                            {"unresolved": unresolved, "requested": len(uncached)},
                        )

                def _fetch_state(number: int) -> tuple[int, bool]:
                    try:
                        issue = self.issue_view(number)
                        is_open = str(issue.get("state") or "").upper() == "OPEN"
                    except (GitHubError, ValueError, TypeError):
                        is_open = False
                    return number, is_open

                max_workers = min(_MAX_ISSUE_STATE_WORKERS, len(unresolved))
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    for number, is_open in pool.map(_fetch_state, unresolved):
                        self._list_cache[("issue_open", number)] = is_open
                        if is_open:
                            open_issues.add(number)

        return open_issues

    def issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]:
        if not issue_numbers:
            return {}

        try:
            return self._graphql_issue_dependencies(issue_numbers)
        except (GitHubError, OSError, ValueError, TypeError):
            logger.warning(
                "Batched issue dependency query failed, falling back to per-issue REST",
                exc_info=True,
            )

        result: dict[int, list[int]] = {}
        for number in issue_numbers:
            deps = get_github_issue_dependencies(self, number)
            result[number] = deps
        return result

    def create_issue(self, title: str, body: str, labels: Sequence[str] = ()) -> int | None:
        if self.dry_run:
            return None
        try:
            matches = check_outbound_write(
                surface="create_issue",
                parts=(("title", title), ("body", body)),
                repo_root=self.repo_root,
                state_dir=getattr(self.runtime, "state_dir", None),
            )
        except OutboundBodyGuardError as exc:
            logger.warning("gh issue create refused: %s", exc)
            return None
        if matches:
            logger.warning(
                "gh issue create refused: %d credential-pattern match(es) in outbound text",
                len(matches),
            )
            return None
        outcome = send(
            self,
            RestRequest.of(
                "POST",
                "repos/{owner}/{repo}/issues",
                body={"title": title, "body": body, "labels": list(labels)},
            ),
        )
        if not is_success(outcome):
            logger.warning(
                "issue create failed: %s",
                failure_text(outcome).strip()[:500] or "(no detail)",
            )
            return None
        assert isinstance(outcome, Response)
        number = number_from_response(outcome)
        if number is None:
            logger.warning(
                "issue create reported success but its response carried no issue number: %r",
                outcome.body[:500],
            )
        return number

    def edit_issue_body(self, number: int, body: str) -> bool:
        if self.dry_run:
            return False
        try:
            matches = check_outbound_write(
                surface="edit_issue_body",
                parts=(("body", body),),
                repo_root=self.repo_root,
                state_dir=getattr(self.runtime, "state_dir", None),
                issue_number=number,
            )
        except OutboundBodyGuardError as exc:
            logger.warning("gh issue #%d body edit refused: %s", number, exc)
            return False
        if matches:
            logger.warning(
                "gh issue #%d body edit refused: %d credential-pattern match(es) in outbound text",
                number,
                len(matches),
            )
            return False
        outcome = send(
            self,
            RestRequest.of(
                "PATCH",
                f"repos/{{owner}}/{{repo}}/issues/{number}",
                body={"body": body},
            ),
        )
        if not is_success(outcome):
            logger.warning(
                "issue #%d body edit failed: %s",
                number,
                failure_text(outcome).strip()[:500] or "(no detail)",
            )
            return False
        return True
