from __future__ import annotations

from pathlib import Path

import pytest
from _fake_transport import FakeAdapter, make_github, ok

from charlie_work.github import GitHub, GitHubError


def test_name_with_owner_caches_within_a_pass(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"full_name": "owner/repo"})])
    )

    first = gh.name_with_owner()
    second = gh.name_with_owner()

    assert first == "owner/repo"
    assert second == "owner/repo"
    assert len(http.api_requests) == 1


def test_name_with_owner_cache_cleared_by_invalidate_list_cache(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"full_name": "owner/repo"})])
    )

    gh.name_with_owner()
    gh.invalidate_list_cache()
    gh.name_with_owner()

    assert len(http.api_requests) == 2


def test_name_with_owner_failure_is_not_cached(tmp_path: Path) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({}), ok({"full_name": "owner/repo"})])
    )

    with pytest.raises(GitHubError):
        gh.name_with_owner()

    assert gh.name_with_owner() == "owner/repo"
    assert len(http.api_requests) == 2


def test_name_with_owner_uses_the_owner_shared_list_cache(tmp_path: Path) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache[("name_with_owner",)] = "seeded/repo"

    assert gh.name_with_owner() == "seeded/repo"
