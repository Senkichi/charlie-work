from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import _load_heartbeat_check
from _worktree_fixtures import _git, _init_repo
from _worktree_fixtures import _wt_scratch as _register_wt_scratch  # noqa: F401 -- registers the wt_scratch fixture (shallow tmp dir for real ``git worktree add``)


def _repo_info(hb: ModuleType, repo_root: Path, tmp_path: Path) -> Any:
    return hb.RepoInfo(
        slug="owner/repo",
        repo_root=repo_root,
        state_dir=tmp_path / "state",
        config_path=tmp_path / "orchestrator.config.yaml",
    )


@pytest.fixture(name="registered_foreign_checkout")
def _registered_foreign_checkout(
    wt_scratch: Path, tmp_path: Path
) -> Iterator[tuple[ModuleType, Any, str, Path]]:
    hb = _load_heartbeat_check()
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-hb-foreign"
    foreign_wt = wt_scratch / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)
    try:
        yield hb, _repo_info(hb, repo_root, tmp_path), branch, foreign_wt
    finally:
        _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_worktree_path_for_branch_resolves_registered_foreign_checkout(
    registered_foreign_checkout: tuple[ModuleType, Any, str, Path],
) -> None:
    hb, repo, branch, foreign_wt = registered_foreign_checkout

    assert hb._worktree_path_for_branch(repo, branch) == foreign_wt
    assert hb._worktree_helpers._registered_worktree_for_branch(repo, branch) == foreign_wt


def test_worktree_path_for_branch_falls_back_to_managed_slug(tmp_path: Path) -> None:
    hb = _load_heartbeat_check()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    repo = _repo_info(hb, repo_root, tmp_path)

    branch = "agent/issue-9999-unregistered"
    assert hb._worktree_helpers._registered_worktree_for_branch(repo, branch) is None
    assert hb._worktree_path_for_branch(repo, branch) == (
        tmp_path / "state" / "worktrees" / "agent-issue-9999-unregistered"
    )
