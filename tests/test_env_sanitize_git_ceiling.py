from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from charlie_work.env_sanitize import sanitize_env
from charlie_work.layout import worker_tmp_dir


def test_sanitize_env_ceilings_worker_tmp_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)

    env = sanitize_env(worktree_path)

    tmp_parent = Path(os.path.realpath(str(worker_tmp_dir(worktree_path).parent)))
    entries = env["GIT_CEILING_DIRECTORIES"].split(os.pathsep)
    assert str(tmp_parent) in entries


def test_sanitize_env_preserves_ambient_git_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/existing/ceiling")

    env = sanitize_env(worktree_path)

    entries = env["GIT_CEILING_DIRECTORIES"].split(os.pathsep)
    assert "/existing/ceiling" in entries


def test_sanitize_env_ceiling_stops_discovery_below_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    subprocess.run(["git", "init"], cwd=worktree_path, check=True, capture_output=True)
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)

    env = sanitize_env(worktree_path)
    scratch = Path(env["TMPDIR"]) / "plain-dir"
    scratch.mkdir()

    result = subprocess.run(
        ["git", "rev-parse", "--git-dir"], cwd=scratch, env=env, capture_output=True
    )

    assert result.returncode != 0
