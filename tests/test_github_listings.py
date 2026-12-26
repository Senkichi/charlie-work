from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _fake_transport import FakeAdapter, make_github, ok
from _fakes_github import FakeGitHub

from charlie_work.github import GitHubError
from charlie_work.github_capabilities.listings import read_listing_pages
from charlie_work.github_transport.outcome import Outcome
from charlie_work.github_transport.request import Request, RestRequest
from charlie_work.local_issues import LocalFileGitHub


def _rows(page: int, size: int = 100) -> list[dict[str, int]]:
    return [
        {"number": number} for number in range((page - 1) * 100 + 1, (page - 1) * 100 + size + 1)
    ]


def _read_table(pages: list[Any], *, max_pages: int | None = None) -> tuple[list[Any], list[int]]:
    requested: list[int] = []

    def fetch_page(page: int) -> Any:
        requested.append(page)
        return pages[page - 1] if page <= len(pages) else []

    rows = read_listing_pages(
        fetch_page,
        per_page=100,
        max_pages=max_pages,
        route="test route",
    )
    return rows, requested


def test_page_helper_stops_on_short_and_empty_pages_and_honours_max_pages() -> None:
    rows, requested = _read_table([_rows(1), _rows(2, 40)])
    assert rows == _rows(1) + _rows(2, 40)
    assert requested == [1, 2]

    rows, requested = _read_table([[]])
    assert rows == []
    assert requested == [1]

    rows, requested = _read_table([_rows(1), _rows(2), _rows(3)], max_pages=2)
    assert rows == _rows(1) + _rows(2)
    assert requested == [1, 2]


def test_page_helper_refuses_a_non_list_page() -> None:
    for answer, type_name in ((None, "NoneType"), ({"message": "x"}, "dict")):
        with pytest.raises(GitHubError, match="refusing to treat an unreadable") as excinfo:
            read_listing_pages(
                lambda _page: answer,
                per_page=100,
                max_pages=None,
                route="test route",
            )
        assert f"returned {type_name}, not a list" in str(excinfo.value)


def test_all_pull_requests_pages_past_fifty(tmp_path: Path) -> None:
    def handler(request: Request) -> Outcome:
        page = int(dict(request.query)["page"])
        return ok(_rows(page, 100 if page <= 51 else 1))

    github, http, _gh = make_github(tmp_path, http=FakeAdapter("http", handler=handler))

    rows = github.all_pull_requests()

    assert len(rows) == 5101
    assert len(http.api_requests) == 52
    assert [int(dict(request.query)["page"]) for request in http.api_requests] == list(
        range(1, 53)
    )


def test_all_pull_requests_sends_the_state_query_and_books_listings(tmp_path: Path) -> None:
    github, http, _gh = make_github(tmp_path, http=FakeAdapter("http", [ok([])]))

    assert github.all_pull_requests(state="open") == []

    expected = RestRequest.of(
        "GET",
        "repos/{owner}/{repo}/pulls",
        query={"state": "open", "per_page": 100, "page": 1},
    ).resolve("octo", "hello")
    first = http.api_requests[0]
    assert first.route == expected.route
    assert first.query == expected.query
    assert [entry.capability for entry in github._transport_v2.take_spend().entries] == [
        "listings"
    ]


def test_all_issues_drops_pull_request_rows_and_normalizes(tmp_path: Path) -> None:
    issue = {"number": 1, "html_url": "https://example.test/issues/1"}
    pull_request = {
        "number": 2,
        "html_url": "https://example.test/pull/2",
        "pull_request": {"url": "https://api.github.test/pulls/2"},
    }
    github, _http, _gh = make_github(
        tmp_path, http=FakeAdapter("http", [ok([issue, pull_request])])
    )

    assert github.all_issues() == [{"number": 1, "url": "https://example.test/issues/1"}]


def test_listings_on_local_and_fake_backends(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")
    with pytest.raises(GitHubError):
        local.all_pull_requests()
    with pytest.raises(GitHubError):
        local.all_issues()

    fake = FakeGitHub()
    assert fake.all_pull_requests() == fake.prs
    assert fake.all_pull_requests(state="open") == []

    scripted_prs = [{"number": 999}]
    fake.ops.answer("all_pull_requests", scripted_prs)
    assert fake.all_pull_requests() is scripted_prs

    scripted_issues = [{"number": 888}]
    fake.ops.answer("all_issues", scripted_issues)
    assert fake.all_issues() is scripted_issues
