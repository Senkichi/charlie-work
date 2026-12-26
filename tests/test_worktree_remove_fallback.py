from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _git_templates import GIT_CONFIG_ENV
from _worktree_fixtures import _git, _init_repo
from charlie_work import worktree
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import remove_worktree


@pytest.fixture(autouse=True)
def _longpaths_for_nested_test_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in GIT_CONFIG_ENV.items():
        monkeypatch.setenv(key, value)


def _force_git_remove_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run_captured = worktree.run_captured

    def failing_git_remove(args, **kwargs):
        if args[:3] == ["git", "worktree", "remove"]:
            return RunResult(returncode=1, stdout="", stderr="simulated lock")
        return real_run_captured(args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", failing_git_remove)


def _add_branch_worktree(tmp_path: Path, branch: str) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    worktree_path = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(worktree_path), "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    return repo_root, worktree_path


def test_remove_worktree_prunes_stale_admin_entry_before_branch_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-1786-prune-before-branch-d"
    repo_root, worktree_path = _add_branch_worktree(tmp_path, branch)
    _force_git_remove_failure(monkeypatch)

    removed = remove_worktree(repo_root, worktree_path, force=True, branch=branch)

    assert removed is True
    assert not worktree_path.exists()
    assert branch not in _git(repo_root, "branch", "--list", branch).stdout
    assert str(worktree_path) not in _git(repo_root, "worktree", "list").stdout


def test_remove_worktree_prunes_before_branch_delete_after_worker_tmp_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-1786-prune-after-retry"
    repo_root, worktree_path = _add_branch_worktree(tmp_path, branch)
    _force_git_remove_failure(monkeypatch)

    real_robust_rmtree = worktree._robust_rmtree
    whole_tree_attempts = {"n": 0}

    def flaky_robust_rmtree(path: Path) -> bool:
        if path == worktree_path:
            whole_tree_attempts["n"] += 1
            if whole_tree_attempts["n"] == 1:
                return False
        return real_robust_rmtree(path)

    monkeypatch.setattr(worktree, "_robust_rmtree", flaky_robust_rmtree)

    removed = remove_worktree(
        repo_root, worktree_path, force=True, branch=branch, sleep=lambda _seconds: None
    )

    assert removed is True
    assert whole_tree_attempts["n"] == 2
    assert not worktree_path.exists()
    assert branch not in _git(repo_root, "branch", "--list", branch).stdout
    assert str(worktree_path) not in _git(repo_root, "worktree", "list").stdout
