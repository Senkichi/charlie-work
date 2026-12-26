from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from _fake_transport import FakeAdapter, failure, graphql_ok, make_github, ok
from charlie_work import github as github_module
from charlie_work.config import RuntimeConfig
from charlie_work.github_transport import FailureKind
from charlie_work.github_transport.request import GraphQLRequest
from charlie_work.instrumentation import _LEVEL_BY_KIND
from charlie_work.pr_create_retry import (
    DEFAULT_BASE_SECONDS,
    DEFAULT_MAX_RETRIES,
    PrCreateRetryResult,
    PrecheckStatus,
    _find_pr_for_head,
    _should_block_create_after_precheck_failure,
    create_pr_with_retry,
)


class _FakePrCreator:
    def __init__(
        self,
        pr_create_responses: list[int | None],
        *,
        existing_prs: list[dict[str, Any]] | None = None,
        pr_list_queue: list[list[dict[str, Any]] | BaseException] | None = None,
    ) -> None:
        self._responses = list(pr_create_responses)
        self._existing_prs = existing_prs if existing_prs is not None else []
        self._pr_list_queue = list(pr_list_queue) if pr_list_queue is not None else None
        self.create_calls: list[dict[str, Any]] = []
        self.pr_list_calls = 0
        self.invalidate_calls = 0

    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None:
        self.create_calls.append({"head": head, "base": base, "title": title, "body": body})
        return self._responses[len(self.create_calls) - 1]

    def pr_list(self) -> list[dict[str, Any]]:
        self.pr_list_calls += 1
        if self._pr_list_queue is not None:
            item = self._pr_list_queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        return self._existing_prs

    def invalidate_list_cache(self) -> None:
        self.invalidate_calls += 1


def _sleep_recorder() -> tuple[list[float], Any]:
    sleeps: list[float] = []

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return sleeps, _sleep


def test_fault_injection_two_failures_then_success() -> None:
    gh = _FakePrCreator([None, None, 5001])
    sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh,
        head="agent/issue-1273",
        base="main",
        title="Salvaged work",
        body="Closes #1273",
        sleep_fn=sleep_fn,
    )

    assert result == PrCreateRetryResult(
        ok=True, pr_number=5001, adopted_existing=False, attempts=3, error=None
    )
    assert len(gh.create_calls) == 3
    assert sleeps == [DEFAULT_BASE_SECONDS, DEFAULT_BASE_SECONDS * 3]


def test_fault_injection_never_raises_and_returns_result_object() -> None:
    gh = _FakePrCreator([None, None, None, None])
    _sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-x", base="main", title="t", body="b", sleep_fn=sleep_fn
    )

    assert isinstance(result, PrCreateRetryResult)
    assert result.ok is False
    assert result.pr_number is None


def test_exhaustion_after_max_retries_reports_error_and_attempt_count() -> None:
    gh = _FakePrCreator([None, None, None, None])
    sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh,
        head="agent/issue-1273",
        base="main",
        title="t",
        body="b",
        max_retries=DEFAULT_MAX_RETRIES,
        sleep_fn=sleep_fn,
    )

    assert result.ok is False
    assert result.pr_number is None
    assert result.adopted_existing is False
    assert result.attempts == DEFAULT_MAX_RETRIES + 1 == 4
    assert result.error is not None
    assert len(gh.create_calls) == 4
    assert sleeps == [10.0, 30.0, 90.0]


def test_pr_create_failed_branch_stranded_registered_as_warning() -> None:
    assert "pr_create_failed_branch_stranded" in _LEVEL_BY_KIND
    assert _LEVEL_BY_KIND["pr_create_failed_branch_stranded"] == "warning"


def test_duplicate_pr_guard_adopts_existing_pr_without_a_second_create() -> None:
    gh = _FakePrCreator(
        [None],
        existing_prs=[{"headRefName": "agent/issue-1273", "number": 4242}],
    )
    sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh,
        head="agent/issue-1273",
        base="main",
        title="t",
        body="b",
        sleep_fn=sleep_fn,
    )

    assert result == PrCreateRetryResult(
        ok=True, pr_number=4242, adopted_existing=True, attempts=1, error=None
    )
    assert len(gh.create_calls) == 1
    assert sleeps == []
    assert gh.pr_list_calls == 1
    assert gh.invalidate_calls == 1


def test_duplicate_pr_guard_ignores_prs_for_other_branches() -> None:
    gh = _FakePrCreator(
        [None, 9001],
        existing_prs=[{"headRefName": "agent/issue-9999", "number": 1}],
    )
    _sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=sleep_fn
    )

    assert result.ok is True
    assert result.pr_number == 9001
    assert result.adopted_existing is False
    assert len(gh.create_calls) == 2


def test_duplicate_pr_guard_survives_a_gh_without_the_optional_methods() -> None:
    class _BareGitHub:
        def __init__(self) -> None:
            self.create_calls = 0

        def pr_create(self, head: str, base: str, title: str, body: str) -> int | None:
            self.create_calls += 1
            return None if self.create_calls == 1 else 7001

    gh = _BareGitHub()
    _sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=sleep_fn
    )

    assert result.ok is True
    assert result.pr_number == 7001
    assert gh.create_calls == 2


def test_find_pr_for_head_classifies_github_error_as_precheck_failed() -> None:
    gh = _FakePrCreator([], pr_list_queue=[github_module.GitHubError("boom")])

    status, pr_number = _find_pr_for_head(gh, "agent/issue-1273")

    assert status is PrecheckStatus.PRECHECK_FAILED
    assert pr_number is None
    assert gh.pr_list_calls == 1


def test_a_precheck_failure_then_recovery_adopts_existing_pr_without_a_second_create() -> None:
    gh = _FakePrCreator(
        [None],
        pr_list_queue=[
            github_module.GitHubError("rate limited"),
            [{"headRefName": "agent/issue-1273", "number": 4242}],
        ],
    )
    sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=sleep_fn
    )

    assert result == PrCreateRetryResult(
        ok=True, pr_number=4242, adopted_existing=True, attempts=1, error=None
    )
    assert len(gh.create_calls) == 1
    assert gh.pr_list_calls == 2
    assert gh.invalidate_calls == 2
    assert sleeps == [DEFAULT_BASE_SECONDS]


def test_b_precheck_failure_persists_exhausts_without_ever_issuing_a_second_create() -> None:
    gh = _FakePrCreator(
        [None],
        pr_list_queue=[
            github_module.GitHubError("rate limited"),
            github_module.GitHubError("rate limited"),
            github_module.GitHubError("rate limited"),
        ],
    )
    sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=sleep_fn
    )

    assert result.ok is False
    assert result.pr_number is None
    assert result.adopted_existing is False
    assert result.attempts == 1
    assert result.error is not None
    assert len(gh.create_calls) == 1
    assert gh.pr_list_calls == 3
    assert sleeps == [DEFAULT_BASE_SECONDS, DEFAULT_BASE_SECONDS * 3, DEFAULT_BASE_SECONDS * 9]


def test_c_first_attempt_never_prechecks_so_a_raising_pr_list_cannot_block_it() -> None:
    gh = _FakePrCreator([5001], pr_list_queue=[])
    sleeps, sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=sleep_fn
    )

    assert result == PrCreateRetryResult(
        ok=True, pr_number=5001, adopted_existing=False, attempts=1, error=None
    )
    assert len(gh.create_calls) == 1
    assert gh.pr_list_calls == 0
    assert sleeps == []


def test_precheck_failure_blocks_creation_only_once_one_is_already_in_flight() -> None:
    assert _should_block_create_after_precheck_failure(PrecheckStatus.PRECHECK_FAILED, 0) is False
    assert _should_block_create_after_precheck_failure(PrecheckStatus.PRECHECK_FAILED, 1) is True
    assert _should_block_create_after_precheck_failure(PrecheckStatus.NOT_FOUND, 1) is False
    assert _should_block_create_after_precheck_failure(PrecheckStatus.FOUND, 1) is False


def test_composition_inner_pre_connection_retry_to_success_never_triggers_outer_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    http = FakeAdapter(
        "http",
        [
            failure(FailureKind.CONNECT, "TLS handshake timeout"),
            ok({"number": 9, "html_url": "https://github.com/o/r/pull/9"}, status=201),
        ],
    )
    gh_list = FakeAdapter(
        "gh", [failure(FailureKind.CONNECT, "TLS handshake timeout")], token="tok-1"
    )
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh, http, _ = make_github(
        tmp_path,
        http=http,
        gh=gh_list,
        runtime=RuntimeConfig(gh_max_retries=3, gh_retry_base_seconds=1.0),
    )
    outer_sleeps, outer_sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=outer_sleep_fn
    )

    assert result.ok is True
    assert result.pr_number == 9
    assert result.attempts == 1
    assert outer_sleeps == []
    assert len(http.calls) == 2


def test_composition_terminal_for_mutation_error_does_trigger_outer_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    creates = [
        ok({"message": "Validation Failed"}, status=422),
        ok({"number": 11, "html_url": "https://github.com/o/r/pull/11"}, status=201),
    ]
    empty_page = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}

    def reply(request):
        if isinstance(request, GraphQLRequest):
            return graphql_ok({"repository": {"pullRequests": empty_page}})
        return creates.pop(0)

    http = FakeAdapter("http", handler=reply)
    gh_list = FakeAdapter("gh", [ok("[]")], token="tok-1")
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh, http, _ = make_github(
        tmp_path,
        http=http,
        gh=gh_list,
        runtime=RuntimeConfig(gh_max_retries=3, gh_retry_base_seconds=1.0),
    )
    outer_sleeps, outer_sleep_fn = _sleep_recorder()

    result = create_pr_with_retry(
        gh, head="agent/issue-1273", base="main", title="t", body="b", sleep_fn=outer_sleep_fn
    )

    assert result.ok is True
    assert result.pr_number == 11
    assert result.attempts == 2
    assert outer_sleeps == [DEFAULT_BASE_SECONDS]
