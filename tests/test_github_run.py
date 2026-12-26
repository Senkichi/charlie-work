from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from _fake_transport import (
    FakeAdapter,
    failure,
    gh_kill_switch_runtime,
    graphql_ok,
    make_github,
    ok,
    send_via_guard,
)
from charlie_work import github as github_module
from charlie_work.config import RuntimeConfig
from charlie_work.github_transport import FailureKind, GraphQLRequest, RestRequest
from charlie_work.github_transport.gh_adapter import GhAdapter


_READ = RestRequest.of("GET", "repos/{owner}/{repo}/issues")
_TLS = 'Post "https://api.github.com/graphql": net/http: TLS handshake timeout'


def _write(gh) -> github_module.GitHubRunResult:  # noqa: ANN001
    return gh.workflow_run_command(123, "rerun")


def _proc(cmd, *, rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    prefix = "HTTP/2.0 200 OK\r\n\r\n" if rc == 0 and "--include" in cmd else ""
    return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout=prefix + out, stderr=err)


class _Spawn:
    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv, stdin, cwd, timeout):
        self.calls.append((list(argv), timeout))
        item = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(item, BaseException):
            raise item
        return item(argv) if callable(item) else item


def _gh(tmp_path: Path, spawn: _Spawn, **runtime: object):
    github, _http, _gh_adapter = make_github(
        tmp_path,
        gh=GhAdapter(tmp_path, spawn=spawn),
        runtime=gh_kill_switch_runtime(**runtime),
    )
    return github


def _fail(err: str, rc: int = 1):
    return lambda cmd: _proc(cmd, rc=rc, err=err)


def _timeout(cmd=None):
    return subprocess.TimeoutExpired(cmd=cmd or "gh", timeout=1.0)


def _issue_list_args() -> list[str]:
    return [
        "issue",
        "list",
        "--state",
        "open",
        "--limit",
        "10",
        "--json",
        github_module.ISSUE_LIST_FIELDS,
    ]


def test_run_retries_transient_read_failure_then_succeeds(monkeypatch, tmp_path: Path) -> None:
    sleeps: list[float] = []
    spawn = _Spawn(
        _fail(_TLS),
        _fail(_TLS),
        lambda cmd: _proc(cmd, out='[{"number": 1}]'),
    )
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    gh = _gh(tmp_path, spawn, gh_max_retries=3, gh_retry_base_seconds=1.0)
    result = send_via_guard(gh, _READ, json_output=True)

    assert result == [{"number": 1}]
    assert len(spawn.calls) == 3
    assert len(sleeps) == 2


@pytest.mark.parametrize(
    "stderr",
    [
        "Bad credentials",
        "Could not resolve to a Issue",
        "HTTP 422: Validation Failed",
    ],
    ids=["bad_credentials", "not_found", "validation"],
)
def test_run_terminal_error_fails_fast_no_retry(stderr: str, monkeypatch, tmp_path: Path) -> None:
    spawn = _Spawn(_fail(stderr))

    gh = _gh(tmp_path, spawn)
    with pytest.raises(github_module.GitHubError):
        send_via_guard(gh, _READ, json_output=True)

    assert len(spawn.calls) == 1


@pytest.mark.parametrize(
    "stderr",
    [
        'Post "https://api.github.com/graphql": i/o timeout',
        "HTTP 502: Bad Gateway",
    ],
    ids=["io_timeout", "gateway_502"],
)
def test_run_mutating_post_send_timeout_not_retried(
    stderr: str, monkeypatch, tmp_path: Path
) -> None:
    spawn = _Spawn(_fail(stderr))
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh = _gh(tmp_path, spawn, gh_max_retries=3)
    result = _write(gh)

    assert result.ok is False
    assert len(spawn.calls) == 1


def test_run_mutating_pre_connection_failure_retried(monkeypatch, tmp_path: Path) -> None:
    sleeps: list[float] = []
    refused = _fail("dial tcp: connect connection refused")
    spawn = _Spawn(refused, refused, lambda cmd: _proc(cmd, out="merged #123"))
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    gh = _gh(tmp_path, spawn, gh_max_retries=3)
    result = _write(gh)

    assert result.ok is True
    assert len(spawn.calls) == 3
    assert len(sleeps) == 2


def test_run_retry_backoff_is_bounded_and_grows(monkeypatch, tmp_path: Path) -> None:
    sleeps: list[float] = []
    spawn = _Spawn(_fail(_TLS))
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(github_module.random, "uniform", lambda a, b: 0.0)

    gh = _gh(tmp_path, spawn, gh_max_retries=2, gh_retry_base_seconds=1.0)
    with pytest.raises(github_module.GitHubError):
        send_via_guard(gh, _READ, json_output=True)

    assert len(spawn.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_run_allow_failure_retries_then_returns_error_result(monkeypatch, tmp_path: Path) -> None:
    sleeps: list[float] = []
    spawn = _Spawn(_fail(_TLS))
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    gh = _gh(tmp_path, spawn, gh_max_retries=1, gh_retry_base_seconds=1.0)
    result = send_via_guard(gh, _READ, json_output=True, allow_failure=True)

    assert isinstance(result, github_module.GitHubRunResult)
    assert result.ok is False
    assert result.returncode == 1
    assert "TLS handshake timeout" in (result.error or "")
    assert len(spawn.calls) == 2
    assert len(sleeps) == 1


def test_run_add_issue_label_retries_pre_connection_then_succeeds(
    monkeypatch, tmp_path: Path
) -> None:
    http = FakeAdapter(
        "http", [failure(FailureKind.CONNECT, "connection refused"), ok([{"name": "x"}])]
    )
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh_adapter = FakeAdapter(
        "gh", [failure(FailureKind.CONNECT, "connection refused")], token="tok-1"
    )
    gh, http, _ = make_github(
        tmp_path, http=http, gh=gh_adapter, runtime=RuntimeConfig(gh_max_retries=3)
    )
    assert gh.add_issue_label(123, "agent:in-progress") is True
    assert len(http.calls) == 2
    assert len(gh_adapter.api_requests) == 1


def test_run_read_command_timeout_retries_then_succeeds(monkeypatch, tmp_path: Path) -> None:
    sleeps: list[float] = []
    spawn = _Spawn(_timeout(), lambda cmd: _proc(cmd, out='[{"number": 1}]'))
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    gh = _gh(tmp_path, spawn, gh_max_retries=3, gh_retry_base_seconds=1.0)
    result = send_via_guard(gh, _READ, json_output=True)

    assert result == [{"number": 1}]
    assert len(spawn.calls) == 2
    assert len(sleeps) == 1


def test_run_read_command_timeout_exhausts_retries_raises(monkeypatch, tmp_path: Path) -> None:
    spawn = _Spawn(_timeout())
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh = _gh(tmp_path, spawn, gh_max_retries=2, gh_retry_base_seconds=1.0)
    with pytest.raises(github_module.GitHubError, match="timed out"):
        send_via_guard(gh, _READ, json_output=True)

    assert len(spawn.calls) == 3


def test_run_mutating_command_timeout_not_retried(monkeypatch, tmp_path: Path) -> None:
    spawn = _Spawn(_timeout())
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh = _gh(tmp_path, spawn, gh_max_retries=3)
    result = _write(gh)

    assert result.ok is False
    assert "timed out" in (result.error or "")
    assert len(spawn.calls) == 1


def test_run_mutating_command_timeout_allow_failure_returns_error_result(
    monkeypatch, tmp_path: Path
) -> None:
    spawn = _Spawn(_timeout())
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh = _gh(tmp_path, spawn, gh_max_retries=3)
    result = _write(gh)

    assert isinstance(result, github_module.GitHubRunResult)
    assert result.ok is False
    assert result.returncode == 124
    assert "timed out" in (result.error or "")
    assert len(spawn.calls) == 1


def test_run_read_command_timeout_allow_failure_terminal_returns_124(
    monkeypatch, tmp_path: Path
) -> None:
    spawn = _Spawn(_timeout())
    monkeypatch.setattr(github_module.time, "sleep", lambda seconds: None)

    gh = _gh(tmp_path, spawn, gh_max_retries=1, gh_retry_base_seconds=1.0)
    result = send_via_guard(gh, _READ, json_output=True, allow_failure=True)

    assert isinstance(result, github_module.GitHubRunResult)
    assert result.ok is False
    assert result.returncode == 124
    assert result.returncode != 0
    assert "timed out" in (result.error or "")
    assert len(spawn.calls) == 2


def test_run_file_not_found_raises_github_error(monkeypatch, tmp_path: Path) -> None:
    gh = _gh(tmp_path, _Spawn(FileNotFoundError("gh not found")))
    with pytest.raises(github_module.GitHubError, match="not installed"):
        send_via_guard(gh, _READ, json_output=True)


def test_run_file_not_found_allow_failure_returns_error_result(
    monkeypatch, tmp_path: Path
) -> None:
    gh = _gh(tmp_path, _Spawn(FileNotFoundError("gh not found")))
    result = send_via_guard(gh, _READ, json_output=True, allow_failure=True)

    assert isinstance(result, github_module.GitHubRunResult)
    assert result.ok is False
    assert result.returncode == 0
    assert "not installed" in (result.error or "")


def test_run_passes_configured_gh_timeout_seconds_to_subprocess_run(
    monkeypatch, tmp_path: Path
) -> None:
    spawn = _Spawn(lambda cmd: _proc(cmd, out="[]"))

    gh = _gh(tmp_path, spawn, gh_timeout_seconds=7.5)
    send_via_guard(gh, _READ, json_output=True)

    assert [timeout for _argv, timeout in spawn.calls] == [7.5]


def test_run_raises_on_empty_stdout_success_not_none(monkeypatch, tmp_path: Path) -> None:
    gh = _gh(tmp_path, _Spawn(lambda cmd: _proc(cmd, out="")))
    with pytest.raises(github_module.GitHubError):
        send_via_guard(gh, _READ, json_output=True)


def test_run_returns_empty_list_for_genuine_empty_json_array(monkeypatch, tmp_path: Path) -> None:
    gh = _gh(tmp_path, _Spawn(lambda cmd: _proc(cmd, out="[]")))

    assert send_via_guard(gh, _READ, json_output=True) == []


@pytest.mark.parametrize(
    ("method_name", "args"),
    [
        ("issue_list", ()),
        ("pr_list", ()),
        pytest.param("issue_view", (123,), id="issue_view"),
        pytest.param("pr_view", (123,), id="pr_view"),
        ("label_list", ()),
    ],
)
def test_wrapper_method_raises_on_unreadable_empty_stdout(
    monkeypatch, tmp_path: Path, method_name: str, args: tuple
) -> None:
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=lambda req: ok("")))
    method = getattr(gh, method_name)
    with pytest.raises(github_module.GitHubError):
        method(*args)


@pytest.mark.parametrize(
    ("method_name", "args", "empty_json_stdout", "expected"),
    [
        ("issue_list", (), "[]", []),
        ("pr_list", (), "[]", []),
        pytest.param("issue_view", (123,), "{}", {}, id="issue_view"),
        pytest.param("pr_view", (123,), "{}", {}, id="pr_view"),
        ("label_list", (), "[]", []),
    ],
)
def test_wrapper_method_returns_empty_for_genuine_empty_json(
    monkeypatch,
    tmp_path: Path,
    method_name: str,
    args: tuple,
    empty_json_stdout: str,
    expected: object,
) -> None:
    page = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    graphql = {
        "issue_list": {"repository": {"issues": page}},
        "pr_list": {"repository": {"pullRequests": page}},
        "issue_view": {"repository": {"issueOrPullRequest": {}}},
        "pr_view": {"repository": {"pullRequest": {}}},
    }

    def handler(request):
        if isinstance(request, GraphQLRequest):
            return graphql_ok(graphql[method_name])
        return ok(json.loads(empty_json_stdout))

    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))
    method = getattr(gh, method_name)
    result = method(*args)

    if isinstance(result, dict):
        result = {k: v for k, v in result.items() if v not in (None, [], "")}
    assert result == expected


def test_run_raises_not_found_error_for_graphql_could_not_resolve(
    monkeypatch, tmp_path: Path
) -> None:
    not_found = (
        "GraphQL: Could not resolve to an issue or pull request with the "
        "number of 1337. (repository.issue)"
    )
    spawn = _Spawn(_fail(not_found))

    gh = _gh(tmp_path, spawn)
    with pytest.raises(github_module.GitHubNotFoundError) as exc_info:
        send_via_guard(gh, _READ, json_output=True)

    assert isinstance(exc_info.value, github_module.GitHubError)
    assert len(spawn.calls) == 1


def test_run_raises_plain_github_error_for_unrelated_terminal_error(
    monkeypatch, tmp_path: Path
) -> None:
    gh = _gh(tmp_path, _Spawn(_fail("some fatal thing")))
    with pytest.raises(github_module.GitHubError) as exc_info:
        send_via_guard(gh, _READ, json_output=True)

    assert not isinstance(exc_info.value, github_module.GitHubNotFoundError)


@pytest.mark.parametrize(
    "error, expected",
    [
        (
            "GraphQL: Could not resolve to an issue or pull request with the "
            "number of 1337. (repository.issue)",
            True,
        ),
        ("Not Found (HTTP 404)", True),
        ("NOT_FOUND", True),
        ("TLS handshake timeout", False),
        ("HTTP 403: Forbidden", False),
    ],
    ids=[
        "graphql_could_not_resolve",
        "rest_404",
        "not_found_token",
        "tls_timeout",
        "http_403",
    ],
)
def test_is_not_found_gh_error_classifies_correctly(error: str, expected: bool) -> None:
    assert github_module._is_not_found_gh_error(error) is expected
