from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import pytest
from _fake_transport import FakeAdapter, make_github, ok
from _fakes_github import FakeGitHub

from charlie_work.github import GitHubError
from charlie_work.github_transport.request import Request
from charlie_work.local_issues import LocalFileGitHub

Surface = Literal["issue_comments", "reviews", "review_comments"]

_SURFACES: tuple[tuple[Surface, str], ...] = (
    ("issue_comments", "issues/7/comments"),
    ("reviews", "pulls/7/reviews"),
    ("review_comments", "pulls/7/comments"),
)


def _two_page_handler(surface_route: str, first: list[Any], second: list[Any]):
    def handler(request: Request) -> Any:
        assert request.route == f"repos/octo/hello/{surface_route}"
        if dict(request.query).get("page") == "2":
            return ok(second)
        link = f'<https://api.github.com/repos/octo/hello/{surface_route}?page=2>; rel="next"'
        return ok(first, headers={"Link": link})

    return handler


@pytest.mark.parametrize(("surface", "surface_route"), _SURFACES)
def test_pr_discussion_reads_every_page_of_each_surface(
    tmp_path: Path, surface: Surface, surface_route: str
) -> None:
    first = [{"id": 1, "body": "first"}, "not-a-dict"]
    second = [{"id": 2, "body": "second"}]
    github, http, _gh = make_github(
        tmp_path,
        http=FakeAdapter("http", handler=_two_page_handler(surface_route, first, second)),
    )

    assert github.pr_discussion(7, surface) == [first[0], second[0]]
    assert [request.route for request in http.api_requests] == [
        f"repos/octo/hello/{surface_route}",
        f"repos/octo/hello/{surface_route}",
    ]
    assert dict(http.api_requests[0].query) == {"per_page": "100"}
    assert dict(http.api_requests[1].query) == {"page": "2"}


def test_pr_discussion_is_none_when_any_page_fails(tmp_path: Path) -> None:
    def failed_second_page(request: Request) -> Any:
        if dict(request.query).get("page") == "2":
            return ok({"message": "bad gateway"}, status=502)
        link = '<https://api.github.com/repos/octo/hello/issues/7/comments?page=2>; rel="next"'
        return ok([{"id": 1}], headers={"Link": link})

    github, _http, _gh = make_github(
        tmp_path, http=FakeAdapter("http", handler=failed_second_page)
    )
    assert github.pr_discussion(7) is None

    dict_body, _dict_http, _dict_gh = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"message": "not a list"})])
    )
    assert dict_body.pr_discussion(7) is None


def test_pr_discussion_is_none_when_the_slug_is_unresolvable(tmp_path: Path) -> None:
    github, http, _gh = make_github(tmp_path, http=FakeAdapter("http", [ok([])]))

    def unresolvable() -> tuple[str, str]:
        raise GitHubError("no GitHub remote")

    object.__setattr__(github, "_repo_owner_name", unresolvable)

    assert github.pr_discussion(7) is None
    assert http.api_requests == []


def test_pr_discussion_books_the_comments_capability(tmp_path: Path) -> None:
    github, _http, _gh = make_github(tmp_path, http=FakeAdapter("http", [ok([])]))

    assert github.pr_discussion(7) == []

    assert [entry.capability for entry in github._transport_v2.take_spend().entries] == [
        "comments"
    ]


def test_pr_discussion_on_local_and_fake_backends(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")
    assert local.pr_discussion(7) is None

    fake = FakeGitHub()
    reviews = [{"id": 3, "body": "review"}]
    fake.pr_external_reviews[7] = reviews
    assert fake.pr_discussion(7, surface="reviews") == reviews
    assert fake.pr_discussion(8, surface="reviews") == []
