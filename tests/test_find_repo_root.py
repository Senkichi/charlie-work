from __future__ import annotations

import subprocess
from pathlib import Path

from _helpers import _init_git_repo


def test_find_repo_root_explicit_raises_on_missing_path(tmp_path: Path) -> None:
    from charlie_work.paths import RepoNotFoundError, find_repo_root

    missing = tmp_path / "no-such-dir"

    try:
        find_repo_root(missing, explicit=True)
    except RepoNotFoundError as exc:
        assert "does not exist" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected RepoNotFoundError")


def test_find_repo_root_explicit_raises_when_not_git_repo(tmp_path: Path) -> None:
    from charlie_work.paths import RepoNotFoundError, find_repo_root

    non_git = tmp_path / "plain-dir"
    non_git.mkdir()

    try:
        find_repo_root(non_git, explicit=True)
    except RepoNotFoundError as exc:
        assert "git work tree" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected RepoNotFoundError")


def test_find_repo_root_resolves_shared_root_from_linked_worktree(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root, runtime_paths

    repo_root, wt = _init_minimal_linked_worktree(tmp_path, "wt-shared")
    main_state_dir = repo_root / ".var" / "charlie-work"
    main_state_dir.mkdir(parents=True)
    (main_state_dir / "state.json").write_text("{}", encoding="utf-8")

    resolved = find_repo_root(wt)
    assert resolved == repo_root.resolve()
    paths = runtime_paths(resolved, ".var/charlie-work")
    assert paths.state_file.exists()
    assert paths.state_file == (repo_root / ".var" / "charlie-work" / "state.json").resolve()


def test_find_repo_root_explicit_main_worktree_returns_main_root(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    resolved = find_repo_root(repo_root, explicit=True)
    assert resolved == repo_root.resolve()


def _init_minimal_linked_worktree(tmp_path: Path, name: str = "wt-explicit") -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    git_dir = repo_root / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tfilemode = false\n\tbare = false\n",
        encoding="utf-8",
    )
    (git_dir / "objects").mkdir()
    (git_dir / "refs").mkdir()

    linked_wt = tmp_path / name
    linked_wt.mkdir()
    admin = git_dir / "worktrees" / name
    admin.mkdir(parents=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    (admin / "gitdir").write_text(f"{linked_wt / '.git'}\n", encoding="utf-8")
    (admin / "HEAD").write_text("ref: refs/heads/agent-issue-648-explicit\n", encoding="utf-8")
    (linked_wt / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    return repo_root, linked_wt


def test_find_repo_root_explicit_linked_worktree_resolves_main_root(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root

    repo_root, linked_wt = _init_minimal_linked_worktree(tmp_path)
    resolved = find_repo_root(linked_wt, explicit=True)
    assert resolved == repo_root.resolve()


def test_find_repo_root_from_subdirectory_of_linked_worktree(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    linked_wt = tmp_path / "wt-subdir"
    subprocess.run(
        ["git", "worktree", "add", "-b", "agent/issue-648-subdir", str(linked_wt), "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    subdir = linked_wt / "src" / "deep"
    subdir.mkdir(parents=True)
    try:
        resolved = find_repo_root(subdir)
        assert resolved == repo_root.resolve()
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(linked_wt)],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )


def test_find_repo_root_no_redirect_honors_linked_worktree(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    linked_wt = tmp_path / "wt-no-redirect"
    subprocess.run(
        ["git", "worktree", "add", "-b", "agent/issue-1600", str(linked_wt), "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        resolved = find_repo_root(linked_wt, redirect_to_main_worktree=False)
        assert resolved == linked_wt.resolve()
        assert resolved != repo_root.resolve()
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(linked_wt)],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )


def test_find_repo_root_no_redirect_in_main_worktree_unchanged(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    resolved = find_repo_root(repo_root, redirect_to_main_worktree=False)
    assert resolved == repo_root.resolve()


def test_find_repo_root_separate_git_dir_main_worktree(tmp_path: Path) -> None:
    from charlie_work.paths import find_repo_root

    repo_root = tmp_path / "repo"
    external_git = tmp_path / "external" / ".git"
    repo_root.mkdir(parents=True, exist_ok=True)
    external_git.parent.mkdir(parents=True, exist_ok=True)
    run = lambda args: subprocess.run(  # noqa: E731
        args, cwd=repo_root, check=True, capture_output=True, text=True
    )
    run(["git", "init", f"--separate-git-dir={external_git}", "--initial-branch=main"])
    run(["git", "config", "user.email", "test@example.test"])
    run(["git", "config", "user.name", "Test User"])
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    run(["git", "add", "README.md"])
    run(["git", "commit", "-m", "initial commit"])
    resolved = find_repo_root(repo_root)
    assert resolved == repo_root.resolve()
    assert resolved != external_git.parent.resolve()
