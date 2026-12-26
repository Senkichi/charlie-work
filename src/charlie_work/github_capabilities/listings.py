from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..github_transport.request import RestRequest
from ._base import CapabilityCollaborator
from ._send import send_json

_PER_PAGE = 100


def read_listing_pages(
    fetch_page: Callable[[int], Any],
    *,
    per_page: int,
    max_pages: int | None,
    route: str,
) -> list[Any]:
    rows: list[Any] = []
    page = 1
    while max_pages is None or page <= max_pages:
        result = fetch_page(page)
        if not isinstance(result, list):
            raise GitHubError(
                f"listings: `{route}` page {page} returned {type(result).__name__}, not a list; "
                "refusing to treat an unreadable listing as an empty one "
                "(that reading would drop every tracked item from state.json)"
            )
        if not result:
            break
        rows.extend(result)
        if len(result) < per_page:
            break
        page += 1
    return rows


def _normalize_reconcile_pr(pr: dict[str, Any]) -> dict[str, Any]:
    if isinstance(pr.get("head"), dict) and pr.get("headRefName") is None:
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        base_repo = (base.get("repo") or {}).get("full_name")
        is_cross_repository = (
            None if head_repo is None or base_repo is None else head_repo != base_repo
        )

        raw_state = str(pr.get("state") or "open").lower()
        if pr.get("merged") or pr.get("merged_at"):
            state = "MERGED"
        elif raw_state == "closed":
            state = "CLOSED"
        else:
            state = "OPEN"

        raw_user = pr.get("user")
        author = {"login": raw_user.get("login")} if isinstance(raw_user, dict) else None
        return {
            "number": pr.get("number"),
            "title": pr.get("title"),
            "url": pr.get("html_url") or pr.get("url"),
            "headRefName": head.get("ref"),
            "baseRefName": base.get("ref"),
            "body": pr.get("body"),
            "state": state,
            "labels": pr.get("labels", []),
            "author": author,
            "isDraft": bool(pr.get("draft")),
            "isCrossRepository": is_cross_repository,
            "headRefOid": head.get("sha"),
            "closedAt": pr.get("closed_at"),
        }

    return pr


def _normalize_reconcile_issue(issue: dict[str, Any]) -> dict[str, Any]:
    if isinstance(issue, dict) and "html_url" in issue:
        normalized = dict(issue)
        normalized["url"] = normalized.pop("html_url")
        return normalized
    return issue


@runtime_checkable
class ListingsLike(Protocol):
    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]: ...

    def all_issues(self) -> list[dict[str, Any]]: ...


class Listings(CapabilityCollaborator):
    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        def fetch_page(page: int) -> Any:
            return send_json(
                self,
                RestRequest.of(
                    "GET",
                    "repos/{owner}/{repo}/pulls",
                    query={"state": state, "per_page": _PER_PAGE, "page": page},
                ),
            )

        rows = read_listing_pages(
            fetch_page,
            per_page=_PER_PAGE,
            max_pages=max_pages,
            route=f"gh api pulls?state={state}",
        )
        return [_normalize_reconcile_pr(row) for row in rows]

    def all_issues(self) -> list[dict[str, Any]]:
        def fetch_page(page: int) -> Any:
            return send_json(
                self,
                RestRequest.of(
                    "GET",
                    "repos/{owner}/{repo}/issues",
                    query={"state": "all", "per_page": _PER_PAGE, "page": page},
                ),
            )

        rows = read_listing_pages(
            fetch_page,
            per_page=_PER_PAGE,
            max_pages=None,
            route="gh api issues?state=all",
        )
        return [
            _normalize_reconcile_issue(issue)
            for issue in rows
            if isinstance(issue, dict) and not issue.get("pull_request")
        ]
