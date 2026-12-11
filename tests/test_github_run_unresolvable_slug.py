"""``GitHub.run(..., allow_failure=True)`` returns a value when the repo slug is unresolvable."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ci_fleet.github import GitHubError

from _fake_transport import FakeAdapter, ok
from _worktree_fixtures import _git, _init_repo

from charlie_work.config import OrchestratorConfig, RuntimeConfig
from charlie_work.github import GitHub, GitHubRunResult
from charlie_work.github_transport import Adapters
from charlie_work.worktree import _default_worktrees_dir, clean_worktrees, create_worktree


def _unlinked_state(issue_number: int) -> dict[str, Any]:
    return {"issues": {str(issue_number): {"number": issue_number}}, "prs": {}, "events": []}


def _github_without_origin(repo_root: Path) -> GitHub:
    # A real GitHub over scripted adapters, deliberately NOT seeding the slug:
    # the repo has no ``origin`` remote, so owner/repo resolution fails.
    return GitHub(
        repo_root,
        dry_run=False,
        runtime=RuntimeConfig(),  # type: ignore[arg-type]
        adapters=Adapters(http=FakeAdapter("http", [ok({})]), gh=FakeAdapter("gh", token="t")),
    )


def test_allow_failure_json_read_returns_a_value_when_the_slug_is_unresolvable(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    gh = _github_without_origin(repo_root)

    result = gh.run(
        ["pr", "view", "7", "--json", "state,mergedAt,headRefOid"],
        json_output=True,
        allow_failure=True,
    )

    assert isinstance(result, GitHubRunResult)
    assert result.ok is False
    assert "origin" in (result.error or "")


def test_json_read_without_allow_failure_still_raises(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    gh = _github_without_origin(repo_root)

    with pytest.raises(GitHubError):
        gh.run(["pr", "view", "7", "--json", "state"], json_output=True)


def test_clean_worktrees_declines_per_worktree_when_the_slug_is_unresolvable(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    (repo_root / "src" / "charlie_work").mkdir(parents=True)
    (repo_root / "src" / "charlie_work" / "__init__.py").write_text("", encoding="utf-8")
    _git(repo_root, "add", "src/charlie_work/__init__.py")
    _git(repo_root, "commit", "-m", "add charlie_work")
    branch = "agent/issue-21-no-origin"
    info = create_worktree(repo_root, branch, base_ref="HEAD")
    gh = _github_without_origin(repo_root)

    result = clean_worktrees(
        repo_root, _default_worktrees_dir(repo_root), _unlinked_state(21), OrchestratorConfig(), gh
    )

    assert info.path.exists()
    assert [entry["branch"] for entry in result.data["skipped"]] == [branch]
    assert "head-branch PR lookup failed" in result.data["skipped"][0]["reason"]
