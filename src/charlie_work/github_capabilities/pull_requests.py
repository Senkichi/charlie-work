from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..issue_linking import linked_issue_number

from ..github_transport.json_read import JsonRead
from ..github_transport.outcome import Response
from ..github_transport.request import ACCEPT_DIFF, RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult, _LIST_LIMIT
from ._pr_mutations import mark_ready
from ._outcome import failure_text, is_success, number_from_response
from ._send import read_json, read_result, send, send_json, send_result, send_text
from .pr_diff_fallback import (
    base_ref_from_rest_pr,
    emit_unavailable_event,
    local_pr_diff,
)

from ..outbound_body_guard import (
    OutboundBodyGuardError,
    check_outbound_write,
    refusal_summary,
)

logger = logging.getLogger(__name__)

PR_LIST_FIELDS = "number,title,url,headRefName,baseRefName,body,isDraft,labels,author,updatedAt,reviewDecision,headRefOid,isCrossRepository,mergeStateStatus,mergeable,state"
PR_LIST_WITH_CHECKS_FIELDS = PR_LIST_FIELDS.replace(
    "reviewDecision,", "reviewDecision,statusCheckRollup,"
)
PR_VIEW_FIELDS = "number,title,url,headRefName,baseRefName,body,isDraft,labels,author,updatedAt,reviewDecision,statusCheckRollup,state,mergeable,additions,deletions,headRefOid,isCrossRepository,mergeStateStatus"

MERGED_PR_LIST_FIELDS = "number,title,body,headRefName,isCrossRepository,state,headRefOid,mergedAt"


class MergedPRSearchResult(list):
    def __init__(self, items: list[Any], ok: bool = True) -> None:
        super().__init__(items)
        self.ok = ok


_PR_URL_RE = re.compile(r"/pull/(\d+)")


# 1590; design doc Section 5, L06). Its body is unchanged -- do not edit the
def _pr_number_from_url(output: str) -> int | None:
    match = None
    for match in _PR_URL_RE.finditer(output):  # noqa: B007 - last match wins
        pass
    return int(match.group(1)) if match is not None else None


@runtime_checkable
class PullRequestsLike(Protocol):
    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None: ...

    def pr_edit(self, number: int, body_file: Path) -> None: ...

    def pr_view(self, number: int, *, fields: str = ...) -> dict[str, Any]: ...

    def pr_list(self) -> list[dict[str, Any]]: ...

    def pr_list_with_checks(self) -> list[dict[str, Any]]: ...

    def pr_diff(self, number: int) -> str | None: ...

    def pr_commits(self, number: int) -> list[dict[str, Any]] | None: ...

    def pr_ready(self, number: int) -> GitHubRunResult: ...

    def merged_pr_list(self) -> list[dict[str, Any]]: ...

    def merged_prs_for_issue(
        self, issue_number: int, branch_prefix: str
    ) -> MergedPRSearchResult: ...


class PullRequests(CapabilityCollaborator):
    def pr_create(
        self,
        head: str,
        base: str,
        title: str,
        body: str,
    ) -> int | None:
        if self.dry_run:
            return 0
        try:
            matches = check_outbound_write(
                surface="pr_create",
                parts=(("title", title), ("body", body)),
                repo_root=self.repo_root,
                state_dir=getattr(self.runtime, "state_dir", None),
            )
        except OutboundBodyGuardError as exc:
            logger.warning("gh pr create refused: %s", exc)
            return None
        if matches:
            logger.warning(
                "gh pr create refused (head=%s base=%s): %d credential-pattern "
                "match(es) in outbound text",
                head,
                base,
                len(matches),
            )
            return None
        outcome = send(
            self,
            RestRequest.of(
                "POST",
                "repos/{owner}/{repo}/pulls",
                body={"head": head, "base": base, "title": title, "body": body},
            ),
        )
        if not is_success(outcome):
            logger.warning(
                "pr create failed (head=%s base=%s): %s",
                head,
                base,
                failure_text(outcome).strip()[:500] or "(no detail)",
            )
            return None
        assert isinstance(outcome, Response)
        number = number_from_response(outcome)
        if number is None:
            logger.warning(
                "pr create reported success for head=%s but its response carried no PR number: %r",
                head,
                outcome.body[:500],
            )
        return number

    def pr_edit(self, number: int, body_file: Path) -> None:
        body = ""
        if not self.dry_run:
            try:
                body = body_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise GitHubError(f"pr_edit #{number}: cannot read body file: {exc}") from exc
            try:
                matches = check_outbound_write(
                    surface="pr_edit",
                    parts=(("body", body),),
                    repo_root=self.repo_root,
                    state_dir=getattr(self.runtime, "state_dir", None),
                    pr_number=number,
                )
            except OutboundBodyGuardError as exc:
                raise GitHubError(f"pr_edit #{number}: {exc}") from exc
            if matches:
                raise GitHubError(refusal_summary("pr_edit", matches))
        send_text(
            self,
            RestRequest.of(
                "PATCH", f"repos/{{owner}}/{{repo}}/pulls/{number}", body={"body": body}
            ),
        )
        if not self.dry_run:
            for cache_key in (("pr_list",), ("pr_list_with_checks",), ("merged_pr_list",)):
                self._list_cache.pop(cache_key, None)

    def pr_list(self) -> list[dict[str, Any]]:
        cache_key = ("pr_list",)
        cached = self._list_cache.get(cache_key)
        if cached is not None:
            return cached
        read = JsonRead(
            "pr", "list", PR_LIST_FIELDS, state="open", limit=_LIST_LIMIT, long_call=True
        )
        result = self._list_json(read, kind="open PRs")
        self._list_cache[cache_key] = result
        return result

    def pr_list_with_checks(self) -> list[dict[str, Any]]:
        cache_key = ("pr_list_with_checks",)
        cached = self._list_cache.get(cache_key)
        if cached is not None:
            return cached
        read = JsonRead(
            "pr",
            "list",
            PR_LIST_WITH_CHECKS_FIELDS,
            state="open",
            limit=_LIST_LIMIT,
            long_call=True,
        )
        result = self._list_json(read, kind="open PRs with checks")
        self._list_cache[cache_key] = result
        return result

    def merged_pr_list(self) -> list[dict[str, Any]]:
        cache_key = ("merged_pr_list",)
        cached = self._list_cache.get(cache_key)
        if cached is not None:
            return cached

        merged: list[dict[str, Any]] = []
        max_pages = (_LIST_LIMIT // 100) + 1
        for page in range(1, max_pages + 1):
            result = send_json(
                self,
                RestRequest.of(
                    "GET",
                    "repos/{owner}/{repo}/pulls",
                    query={
                        "state": "closed",
                        "sort": "updated",
                        "direction": "desc",
                        "per_page": 100,
                        "page": page,
                    },
                    long_call=True,
                ),
            )
            if not isinstance(result, list):
                raise GitHubError(
                    "merged_pr_list: gh api returned no parseable list for "
                    f"page {page}; cannot distinguish empty result from unusable response"
                )
            page_prs = result
            if not page_prs:
                break
            for pr in page_prs:
                if pr.get("merged_at"):
                    merged.append(self._normalize_rest_pr(pr))
                if len(merged) >= _LIST_LIMIT:
                    break
            if len(merged) >= _LIST_LIMIT:
                break

        self._list_cache[cache_key] = merged
        return merged

    def pr_view(self, number: int, *, fields: str = PR_VIEW_FIELDS) -> dict[str, Any]:
        result = read_json(self, JsonRead("pr", "view", fields, number=number))
        return result if isinstance(result, dict) else {}

    def pr_diff(self, number: int) -> str | None:
        result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/pulls/{number}", accept=ACCEPT_DIFF),
        )
        if result.ok and isinstance(result.value, str):
            return result.value
        remote_error = (result.error or "").strip() or "diff fetch failed"
        base_read = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/pulls/{number}"),
            json_output=True,
        )
        base_ref = base_ref_from_rest_pr(base_read.value) if base_read.ok else None
        if base_ref is not None:
            local = local_pr_diff(self.repo_root, number, base_ref)
            if local is not None:
                logger.warning(
                    "pr_diff #%d: remote diff failed (%s); serving the local "
                    "git fallback vs origin/%s",
                    number,
                    remote_error,
                    base_ref,
                )
                return local
        fallback_note = " (local git fallback unavailable or failed)"
        emit_unavailable_event(
            self.repo_root,
            getattr(self.runtime, "state_dir", None),
            number,
            remote_error,
        )
        logger.warning(
            "pr_diff #%d unavailable: %s%s",
            number,
            remote_error,
            fallback_note,
        )
        return None

    def pr_commits(self, number: int) -> list[dict[str, Any]] | None:
        result = send_result(
            self,
            RestRequest.of(
                "GET", f"repos/{{owner}}/{{repo}}/pulls/{number}/commits", query={"per_page": 100}
            ),
            json_output=True,
        )
        return result.value if result.ok and isinstance(result.value, list) else None

    def pr_ready(self, number: int) -> GitHubRunResult:
        return mark_ready(self, number)

    def merged_prs_for_issue(
        self,
        issue_number: int,
        branch_prefix: str,
    ) -> MergedPRSearchResult:
        read = JsonRead(
            "pr",
            "search",
            MERGED_PR_LIST_FIELDS,
            state="merged",
            search=f'"#{issue_number}"',
            limit=20,
        )
        result = read_result(self, read)
        if not result.ok:
            logger.warning(
                "Failed to search merged PRs for issue #%d: %s",
                issue_number,
                result.error,
            )
            return MergedPRSearchResult([], ok=False)
        items = result.value if isinstance(result.value, list) else []

        matched: list[dict[str, Any]] = []
        for pr in items:
            if str(pr.get("state") or "").upper() != "MERGED":
                continue
            bound = linked_issue_number(
                pr,
                is_cross_repository=pr.get("isCrossRepository"),
                branch_prefix=branch_prefix,
            )
            if bound == issue_number:
                matched.append(pr)
        return MergedPRSearchResult(matched, ok=True)
