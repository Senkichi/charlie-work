from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from charlie_work import worktree
from charlie_work.env_sanitize import sanitize_env
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import remove_worktree


def _init_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main"], cwd=repo_root, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=repo_root, check=True, capture_output=True
    )
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True, capture_output=True
    )


def test_sanitize_env_points_tmp_vars_at_worktree_local_dir(tmp_path: Path) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    env = sanitize_env(worktree_path)

    expected = worktree_path / ".var" / "worker-tmp"
    assert env.get("TMP") == str(expected)
    assert env.get("TEMP") == str(expected)
    assert env.get("TMPDIR") == str(expected)
    assert expected.is_dir()


def test_sanitize_env_two_concurrent_worktrees_get_distinct_tmp_dirs(tmp_path: Path) -> None:
    worktree_a = tmp_path / "worktrees" / "issue-1"
    worktree_b = tmp_path / "worktrees" / "issue-2"
    worktree_a.mkdir(parents=True)
    worktree_b.mkdir(parents=True)

    env_a = sanitize_env(worktree_a)
    env_b = sanitize_env(worktree_b)

    assert env_a["TMP"] != env_b["TMP"]
    assert env_a["TEMP"] != env_b["TEMP"]
    assert env_a["TMPDIR"] != env_b["TMPDIR"]
    assert Path(env_a["TMP"]).is_relative_to(worktree_a)
    assert Path(env_b["TMP"]).is_relative_to(worktree_b)


def test_tmp_env_reaches_a_real_spawned_subprocess(tmp_path: Path) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    env = sanitize_env(worktree_path)

    result = subprocess.run(
        [sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    expected = worktree_path / ".var" / "worker-tmp"
    assert Path(result.stdout.strip()) == expected


def test_sanitize_env_clears_stale_content_from_a_previous_round(tmp_path: Path) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    env_round_1 = sanitize_env(worktree_path)
    stale_file = Path(env_round_1["TMP"]) / "pr-body.md"
    stale_file.write_text("round 1's PR body", encoding="utf-8")
    assert stale_file.exists()

    env_round_2 = sanitize_env(worktree_path)

    assert env_round_2["TMP"] == env_round_1["TMP"]
    assert not stale_file.exists()


def test_sanitize_env_seeds_worker_tmp_with_a_self_ignoring_gitignore(tmp_path: Path) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()

    env = sanitize_env(worktree_path)
    gitignore = Path(env["TMP"]) / ".gitignore"

    assert gitignore.exists()
    assert gitignore.read_text(encoding="utf-8").strip() == "*"


def test_worker_tmp_dir_is_invisible_to_git_status_without_a_repo_level_gitignore_rule(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    worktree_path = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "agent/gitignore-test", str(worktree_path), "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    env = sanitize_env(worktree_path)
    (Path(env["TMP"]) / "scratch.txt").write_text("scratch", encoding="utf-8")

    result = subprocess.run(
        ["git", "status", "--porcelain=v2", "-z", "--untracked-files=all"],
        cwd=worktree_path,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout == ""


def test_worker_tmp_dir_reclaimed_by_worktree_removal(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    worktree_path = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "agent/tmp-reclaim-test", str(worktree_path), "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    env = sanitize_env(worktree_path)
    tmp_dir = Path(env["TMP"])
    (tmp_dir / "scratch.txt").write_text("scratch", encoding="utf-8")
    assert tmp_dir.is_dir()

    removed = remove_worktree(
        repo_root, worktree_path, force=True, branch="agent/tmp-reclaim-test"
    )

    assert removed is True
    assert not tmp_dir.exists()
    assert not worktree_path.exists()


def _make_removal_worktree(tmp_path: Path, branch: str) -> tuple[Path, Path, Path]:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    worktree_path = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(worktree_path), "main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    env = sanitize_env(worktree_path)
    tmp_dir = Path(env["TMP"])
    (tmp_dir / "locked.bin").write_text("held open by a just-killed child", encoding="utf-8")
    return repo_root, worktree_path, tmp_dir


def test_remove_worktree_recovers_when_worker_tmp_handle_releases_after_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/tmp-lock-recovers"
    repo_root, worktree_path, _ = _make_removal_worktree(tmp_path, branch)

    real_run_captured = worktree.run_captured

    def failing_git_remove(args, **kwargs):
        if args[:3] == ["git", "worktree", "remove"]:
            return RunResult(returncode=1, stdout="", stderr="simulated lock")
        return real_run_captured(args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", failing_git_remove)

    real_robust_rmtree = worktree._robust_rmtree
    whole_tree_attempts = {"n": 0}

    def flaky_robust_rmtree(path: Path) -> bool:
        if path == worktree_path:
            whole_tree_attempts["n"] += 1
            if whole_tree_attempts["n"] == 1:
                return False
        return real_robust_rmtree(path)

    monkeypatch.setattr(worktree, "_robust_rmtree", flaky_robust_rmtree)

    removed = remove_worktree(repo_root, worktree_path, force=True, sleep=lambda _seconds: None)

    assert removed is True
    assert not worktree_path.exists()
    assert whole_tree_attempts["n"] == 2


def test_remove_worktree_logs_worker_tmp_dir_when_removal_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    branch = "agent/tmp-lock-persists"
    repo_root, worktree_path, tmp_dir = _make_removal_worktree(tmp_path, branch)

    real_run_captured = worktree.run_captured

    def failing_git_remove(args, **kwargs):
        if args[:3] == ["git", "worktree", "remove"]:
            return RunResult(returncode=1, stdout="", stderr="simulated persistent lock")
        return real_run_captured(args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", failing_git_remove)
    monkeypatch.setattr(worktree, "_robust_rmtree", lambda path: False)

    with caplog.at_level(logging.WARNING, logger="charlie_work.worktree"):
        removed = remove_worktree(
            repo_root, worktree_path, force=True, sleep=lambda _seconds: None
        )

    assert removed is False
    assert any(str(tmp_dir) in record.message for record in caplog.records)
