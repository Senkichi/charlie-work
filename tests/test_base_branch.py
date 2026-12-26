from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _clone_repo, _git
from charlie_work.base_branch import resolve_base_branch_name


def _init_repo_with_branch(repo_root: Path, initial_branch: str) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )
    run(["git", "init", f"--initial-branch={initial_branch}"])
    run(["git", "config", "user.email", "test@example.test"])
    run(["git", "config", "user.name", "Test User"])
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    run(["git", "add", "README.md"])
    run(["git", "commit", "-m", "initial commit"])


def test_resolve_base_branch_name_derives_trunk_default(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo_with_branch(remote_repo, "trunk")
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    symref = _git(repo_root, "symbolic-ref", "refs/remotes/origin/HEAD")
    assert symref.stdout.strip() == "refs/remotes/origin/trunk"

    assert resolve_base_branch_name(repo_root, "") == "trunk"


def test_resolve_base_branch_name_falls_back_to_main_when_repo_silent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo_with_branch(repo_root, "main")

    with caplog.at_level("WARNING", logger="charlie_work.base_branch"):
        assert resolve_base_branch_name(repo_root, "") == "main"
    assert any("falling back to hardcoded 'main'" in record.message for record in caplog.records)


def test_resolve_base_branch_name_strips_origin_prefix(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo_with_branch(repo_root, "main")
    assert resolve_base_branch_name(repo_root, "origin/develop") == "develop"
    assert resolve_base_branch_name(repo_root, "refs/remotes/origin/release") == "release"
    assert resolve_base_branch_name(repo_root, "refs/heads/feature") == "feature"


def test_resolve_base_branch_name_heals_missing_origin_head(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo_with_branch(remote_repo, "trunk")
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    subprocess.run(
        ["git", "symbolic-ref", "--delete", "refs/remotes/origin/HEAD"],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )

    assert resolve_base_branch_name(repo_root, "") == "trunk"

    symref = subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert symref.stdout.strip() == "refs/remotes/origin/trunk"


def test_resolve_base_branch_name_returns_main_when_origin_unhealable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo_with_branch(repo_root, "main")
    _git(repo_root, "remote", "add", "origin", str(tmp_path / "does-not-exist"))

    with caplog.at_level("WARNING", logger="charlie_work.base_branch"):
        assert resolve_base_branch_name(repo_root, "") == "main"
    assert any(
        "falling back to hardcoded 'main'" in record.message and "issue #239" in record.message
        for record in caplog.records
    )
