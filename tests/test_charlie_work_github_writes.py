"""GitHub mutating calls: label add/remove, branch delete, dry-run mutating-command guard, token-mint retry.

Split out of ``tests/test_charlie_work.py`` (issue #1554,
Track-1 wave 8/8).
"""

from __future__ import annotations

from pathlib import Path
from _fake_transport import FakeAdapter, failure, make_github, ok, sent
from charlie_work.github_transport import FailureKind, RestRequest
from charlie_work.github_transport.guarded import is_retryable


def _rejected():
    """A non-transient API rejection (never retried)."""
    return ok('{"message": "Validation Failed"}', status=422)


def test_github_delete_branch_failure_returns_false(tmp_path: Path) -> None:
    """A rejected delete (422) is a False result, not a raise."""
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [_rejected()]))

    assert gh.delete_branch("agent/issue-1-x") is False


def test_github_add_issue_label_failure_does_not_raise(tmp_path: Path) -> None:
    """C5 boundary test: a rejected add_issue_label returns a value, does not raise."""
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [_rejected()]))

    gh.add_issue_label(123, "agent:in-progress")


def test_github_remove_issue_label_failure_does_not_raise(tmp_path: Path) -> None:
    """C5 boundary test: a rejected remove_issue_label returns a value, does not raise."""
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [_rejected()]))

    gh.remove_issue_label(123, "agent:in-progress")


def test_github_add_issue_label_returns_false_on_failure(tmp_path: Path) -> None:
    """Boolean-truthfulness test: add_issue_label returns False when the request is rejected."""
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [_rejected()]))

    result = gh.add_issue_label(123, "agent:in-progress")
    assert result is False, "add_issue_label must return False on failure"


def test_github_add_issue_label_returns_true_on_success(tmp_path: Path) -> None:
    """Boolean-truthfulness test: add_issue_label returns True on a successful request."""
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([{"name": "x"}])]))
    result = gh.add_issue_label(123, "agent:in-progress")
    assert result is True, "add_issue_label must return True on success"
    assert sent(http) == [
        ("POST", "repos/{owner}/{repo}/issues/123/labels", {"labels": ["agent:in-progress"]})
    ]


def test_github_remove_issue_label_returns_false_on_failure(tmp_path: Path) -> None:
    """Boolean-truthfulness test: remove_issue_label returns False when the request is rejected."""
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [_rejected()]))

    result = gh.remove_issue_label(123, "agent:in-progress")
    assert result is False, "remove_issue_label must return False on failure"


def test_github_remove_issue_label_returns_true_on_success(tmp_path: Path) -> None:
    """Boolean-truthfulness test: remove_issue_label returns True on a successful request."""
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok([])]))
    result = gh.remove_issue_label(123, "agent:in-progress")
    assert result is True, "remove_issue_label must return True on success"
    assert sent(http) == [
        ("DELETE", "repos/{owner}/{repo}/issues/123/labels/agent%3Ain-progress", None)
    ]


def test_github_dry_run_skips_mutating_command(tmp_path: Path) -> None:
    gh, http, gh_adapter = make_github(tmp_path, dry_run=True)

    out = gh.workflow_run_command(7, "cancel")

    assert out.ok is True
    assert http.calls == [] and gh_adapter.calls == []  # nothing sent for a mutation


def test_github_dry_run_allows_readonly_command(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True, http=FakeAdapter("http", [ok([])]))

    gh.issue_list(labels=["x"])

    assert len(http.calls) == 1  # read-only command still executes under dry-run


def test_is_mutating_blocks_the_argv_delete_branch_actually_builds(tmp_path: Path) -> None:
    """#914/#917: `-X DELETE` classified as read-only, so `--dry-run` really deleted
    PR head branches.

    The request is captured from `delete_branch` itself rather than written out by
    hand, so the gate cannot drift away from its most destructive caller. Mutation-ness
    is now derived from the request's method, and the transport -- not a per-caller
    guard -- suppresses the write under dry-run.
    """
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok("", status=204)]))
    assert gh.delete_branch("feature/x") is True
    assert len(http.api_requests) == 1
    assert http.api_requests[0].is_mutation is True

    dry, dry_http, _ = make_github(tmp_path, dry_run=True)
    assert dry.delete_branch("feature/x") is True
    assert dry_http.calls == []


def test_token_minting_posts_do_not_retry_post_send_failures() -> None:
    """Credential-minting POSTs must retry only on provable pre-send failures.

    The guard's retry policy (``is_retryable``) grants reads a retry on any
    transient failure and restricts mutations to failures that provably happened
    before the request was sent, so a request that may already have been applied
    is never re-sent.

    A post-send timeout on a request GitHub had actually served would mint a
    second token, so pin it here -- a future reclassification of a POST would
    otherwise reopen the loop with every other test still green (#919).
    """
    for route in (
        "repos/{owner}/{repo}/actions/runners/remove-token",
        "repos/{owner}/{repo}/actions/runners/registration-token",
    ):
        request = RestRequest("POST", route)
        assert request.is_mutation is True, route
        # Ambiguous: the request may have been served before the read timed out.
        assert is_retryable(failure(FailureKind.TIMEOUT, "i/o timeout"), is_mutation=True) is False
        # Provably pre-send -- no token can have been minted, so retrying is safe.
        assert (
            is_retryable(failure(FailureKind.CONNECT, "connection refused"), is_mutation=True)
            is True
        )

    # Control: a read is still granted the unconditional retry, so the assertions
    # above are about the mutating classification and not about the error kind.
    read = RestRequest("GET", "repos/{owner}/{repo}/actions/runners")
    assert read.is_mutation is False
    assert is_retryable(failure(FailureKind.TIMEOUT, "i/o timeout"), is_mutation=False) is True
