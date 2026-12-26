from __future__ import annotations

import json
import pathlib

import pytest

from _fake_transport import FakeAdapter, failure, make_github, ok
from charlie_work.github import GitHub, _pr_number_from_url
from charlie_work.github_transport import CliRequest, FailureKind, RestRequest

_URL = "https://github.com/Senkichi/charlie-work/pull/1234"


def _client(
    tmp_path: pathlib.Path, reply: object | None = None, *, dry_run: bool = False
) -> tuple[GitHub, FakeAdapter]:
    script = [reply if reply is not None else ok({"number": 1234, "html_url": _URL}, status=201)]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", script), dry_run=dry_run)
    return gh, http


def test_pr_create_does_not_send_a_json_flag(tmp_path: pathlib.Path) -> None:
    gh, http = _client(tmp_path)
    gh.pr_create(head="agent/issue-1", base="main", title="t", body="b")

    assert len(http.calls) == 1
    request = http.api_requests[0]
    assert isinstance(request, RestRequest)
    assert (request.method, request.route) == ("POST", "repos/octo/hello/pulls")
    assert not [r for r in http.requests if isinstance(r, CliRequest)]


def test_every_flag_pr_create_sends_is_accepted_by_the_installed_gh(
    tmp_path: pathlib.Path,
) -> None:
    gh, http = _client(tmp_path)
    gh.pr_create(head="agent/issue-1", base="main", title="t", body="b")

    sent_fields = set(json.loads(http.api_requests[0].body or "{}"))
    assert sent_fields == {"head", "base", "title", "body"}
    documented = {"title", "head", "base", "body", "draft", "maintainer_can_modify", "issue"}
    unsupported = sorted(sent_fields - documented)
    assert not unsupported, f"pr_create sends fields the pulls API does not accept: {unsupported}"


def test_pr_create_returns_the_number_from_the_url(tmp_path: pathlib.Path) -> None:
    gh, _ = _client(tmp_path, ok({"number": 1234, "html_url": _URL}, status=201))
    assert gh.pr_create(head="h", base="main", title="t", body="b") == 1234


def test_pr_create_prefers_the_last_url_in_the_output(tmp_path: pathlib.Path) -> None:
    noisy = {
        "number": 1234,
        "html_url": _URL,
        "body": "note: supersedes https://github.com/Senkichi/charlie-work/pull/900",
    }
    gh, _ = _client(tmp_path, ok(noisy, status=201))
    assert gh.pr_create(head="h", base="main", title="t", body="b") == 1234


@pytest.mark.parametrize(
    "output, expected",
    [
        (_URL, 1234),
        (f"{_URL}\n", 1234),
        ("https://github.com/o/r/pull/7", 7),
        ("", None),
        ("no url here", None),
        ("https://github.com/o/r/issues/12", None),
    ],
)
def test_pr_number_from_url(output: str, expected: int | None) -> None:
    assert _pr_number_from_url(output) == expected


def test_pr_create_returns_none_when_gh_fails(tmp_path: pathlib.Path) -> None:
    reply = ok({"message": "A pull request already exists"}, status=422)
    gh, http = _client(tmp_path, reply)
    assert gh.pr_create(head="h", base="main", title="t", body="b") is None
    assert len(http.calls) == 1


def test_pr_create_logs_the_stderr_when_gh_fails(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    gh, _ = _client(tmp_path, ok({"message": "Validation Failed"}, status=422))
    with caplog.at_level("WARNING"):
        gh.pr_create(head="h", base="main", title="t", body="b")
    assert "Validation Failed" in caplog.text


def test_pr_create_returns_none_when_output_has_no_url(tmp_path: pathlib.Path) -> None:
    gh, _ = _client(tmp_path, ok({"unexpected": "shape"}, status=201))
    assert gh.pr_create(head="h", base="main", title="t", body="b") is None


def test_pr_create_is_a_no_op_under_dry_run(tmp_path: pathlib.Path) -> None:
    gh, http = _client(tmp_path, dry_run=True)
    assert gh.pr_create(head="h", base="main", title="t", body="b") == 0
    assert http.calls == []


def test_pr_create_returns_none_when_gh_is_missing(tmp_path: pathlib.Path) -> None:
    gh, _ = _client(tmp_path, failure(FailureKind.CLI_MISSING, "gh not found"))
    assert gh.pr_create(head="h", base="main", title="t", body="b") is None
