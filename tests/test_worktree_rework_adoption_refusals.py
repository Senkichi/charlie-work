from __future__ import annotations

from pathlib import Path

import pytest

from _worktree_fixtures import _git, _init_repo
from _worktree_shared_fixtures import _force_capture_failure
from charlie_work.worktree import (
    WorktreeForeignWriterError,
    WorktreeUnsafeError,
    create_worktree,
    remove_worktree,
)


def test_rework_refuses_foreign_worktree_at_unexpected_path(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1118-foreign"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch_name)
    (foreign_wt / "README.md").write_text("operator's uncommitted edit\n", encoding="utf-8")

    worktrees_dir = tmp_path / "charlie-worktrees"

    with pytest.raises(WorktreeForeignWriterError) as exc_info:
        create_worktree(repo_root, branch_name, rework=True, worktrees_dir=worktrees_dir)

    assert exc_info.value.worktree_path == foreign_wt
    assert exc_info.value.pid is None
    assert exc_info.value.session_id is None
    assert (foreign_wt / "README.md").read_text(encoding="utf-8") == (
        "operator's uncommitted edit\n"
    )

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_rework_refuses_dirty_worktree_at_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1118-dirty"
    worktrees_dir = tmp_path / "charlie-worktrees"
    info = create_worktree(repo_root, branch_name, base_ref="HEAD", worktrees_dir=worktrees_dir)
    (info.path / "file.txt").write_text("committed\n", encoding="utf-8")
    _git(info.path, "add", "file.txt")
    _git(info.path, "commit", "-m", "initial work")

    (info.path / "file.txt").write_text("uncommitted foreign edit\n", encoding="utf-8")

    _force_capture_failure(monkeypatch)
    with pytest.raises(WorktreeUnsafeError):
        create_worktree(repo_root, branch_name, rework=True, worktrees_dir=worktrees_dir)

    _git(info.path, "checkout", "--", "file.txt")
    remove_worktree(repo_root, info.path, branch=branch_name)


def test_rework_recovery_allows_dirty_worktree(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1118-recovery"
    worktrees_dir = tmp_path / "charlie-worktrees"
    info = create_worktree(repo_root, branch_name, base_ref="HEAD", worktrees_dir=worktrees_dir)
    (info.path / "file.txt").write_text("committed\n", encoding="utf-8")
    _git(info.path, "add", "file.txt")
    _git(info.path, "commit", "-m", "initial work")

    (info.path / "partial.txt").write_text("partial work\n", encoding="utf-8")

    recovery = {"branch_name": branch_name}
    info2 = create_worktree(
        repo_root,
        branch_name,
        rework=True,
        recovery=recovery,
        worktrees_dir=worktrees_dir,
    )

    assert info2.path == info.path
    assert (info2.path / "partial.txt").read_text(encoding="utf-8") == "partial work\n"

    _git(info.path, "checkout", "--", ".")
    remove_worktree(repo_root, info.path, branch=branch_name)
