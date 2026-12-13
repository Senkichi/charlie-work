"""Tests for ``GitHub.edit_issue_comment`` (issue #3609)."""

from __future__ import annotations

import json
from pathlib import Path

from _fake_transport import FakeAdapter, failure, graphql_ok, make_github
from charlie_work.github import GitHub
from charlie_work.github_transport import FailureKind, GraphQLRequest
from charlie_work.instrumentation import query_events


def _client(
    tmp_path: Path, reply: object | None = None, *, dry_run: bool = False
) -> tuple[GitHub, FakeAdapter]:
    script = [
        reply
        if reply is not None
        else graphql_ok({"updateIssueComment": {"issueComment": {"id": "IC_node"}}})
    ]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", script), dry_run=dry_run)
    return gh, http


def test_edit_issue_comment_sends_update_mutation(tmp_path: Path) -> None:
    gh, http = _client(tmp_path)

    assert gh.edit_issue_comment("IC_node", "clean body") is True

    assert len(http.api_requests) == 1
    request = http.api_requests[0]
    assert isinstance(request, GraphQLRequest)
    assert request.document.startswith("mutation($id: ID!, $body: String!)")
    assert "updateIssueComment(input: {id: $id, body: $body})" in request.document
    assert json.loads(request.variables) == {"id": "IC_node", "body": "clean body"}


def test_edit_issue_comment_transport_failure_returns_false(tmp_path: Path) -> None:
    gh, _ = _client(tmp_path, reply=failure(FailureKind.SENT_NO_RESPONSE))

    assert gh.edit_issue_comment("IC_node", "clean body") is False


def test_edit_issue_comment_dry_run_sends_nothing(tmp_path: Path) -> None:
    gh, http = _client(tmp_path, dry_run=True)

    assert gh.edit_issue_comment("IC_node", "clean body") is False
    assert http.calls == []


def test_edit_issue_comment_refuses_secret_body_before_transport(tmp_path: Path) -> None:
    mix = "x7K9pQ2mN4vB8wL1cR3tY6uI0oP5aS2dF4gH9jZq"
    secret = "gho_" + (mix * 2)[:36]
    gh, http = _client(tmp_path)

    assert gh.edit_issue_comment("IC_node", f"notes {secret}") is False

    assert http.calls == []
    events = query_events(
        tmp_path / ".var" / "charlie-work" / "state.json", kind="outbound_body_secret_refused"
    )
    assert len(events) == 1
    assert events[0]["payload"]["surface"] == "edit_issue_comment"
