from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..github_transport.request import GraphQLRequest, RestRequest
from ..outbound_body_guard import (
    OutboundBodyGuardError,
    check_outbound_write,
    refusal_summary,
)
from ._base import CapabilityCollaborator
from ._outcome import failure_text, is_success
from ._send import send, send_text

logger = logging.getLogger(__name__)

_UPDATE_COMMENT_MUTATION = (
    "mutation($id: ID!, $body: String!) {"
    " updateIssueComment(input: {id: $id, body: $body}) { issueComment { id } } }"
)


@runtime_checkable
class CommentsLike(Protocol):
    def issue_comment(self, number: int, body_file: Path) -> None: ...

    def pr_comment(self, number: int, body_file: Path) -> None: ...

    def edit_issue_comment(self, comment_id: str, body: str) -> bool: ...


class Comments(CapabilityCollaborator):
    def _guard_comment_body(self, surface: str, number: int, body_file: Path) -> str:
        if self.dry_run:
            return ""
        try:
            body = body_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise GitHubError(f"{surface} #{number}: cannot read body file: {exc}") from exc
        try:
            matches = check_outbound_write(
                surface=surface,
                parts=(("body", body),),
                repo_root=self.repo_root,
                state_dir=getattr(self.runtime, "state_dir", None),
                issue_number=number if surface == "issue_comment" else None,
                pr_number=number if surface == "pr_comment" else None,
            )
        except OutboundBodyGuardError as exc:
            raise GitHubError(f"{surface} #{number}: {exc}") from exc
        if matches:
            raise GitHubError(refusal_summary(surface, matches))
        return body

    def _post_comment(self, number: int, body: str) -> None:
        send_text(
            self,
            RestRequest.of(
                "POST",
                f"repos/{{owner}}/{{repo}}/issues/{number}/comments",
                body={"body": body},
            ),
        )

    def issue_comment(self, number: int, body_file: Path) -> None:
        self._post_comment(number, self._guard_comment_body("issue_comment", number, body_file))

    def pr_comment(self, number: int, body_file: Path) -> None:
        self._post_comment(number, self._guard_comment_body("pr_comment", number, body_file))

    def edit_issue_comment(self, comment_id: str, body: str) -> bool:
        if self.dry_run:
            return False
        try:
            matches = check_outbound_write(
                surface="edit_issue_comment",
                parts=(("body", body),),
                repo_root=self.repo_root,
                state_dir=getattr(self.runtime, "state_dir", None),
            )
        except OutboundBodyGuardError as exc:
            logger.warning("gh comment edit refused: %s", exc)
            return False
        if matches:
            logger.warning(
                "gh comment edit refused: %d credential-pattern match(es) in outbound text",
                len(matches),
            )
            return False
        outcome = send(
            self,
            GraphQLRequest.of(_UPDATE_COMMENT_MUTATION, {"id": comment_id, "body": body}),
        )
        if not is_success(outcome):
            logger.warning(
                "comment edit failed: %s", failure_text(outcome).strip()[:500] or "(no detail)"
            )
            return False
        return True
