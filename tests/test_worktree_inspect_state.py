from __future__ import annotations

from pathlib import Path

import pytest

from _worktree_fixtures import _git
from _worktree_shared_fixtures import _init_repo_with_remote
from charlie_work.config import OrchestratorConfig
from charlie_work.worktree import (
    WorktreeState,
    create_worktree,
    inspect_worktree_state,
    remove_worktree,
)


def test_inspect_worktree_state_completed(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    info = create_worktree(repo, "agent/issue-1", base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")

    inspection = inspect_worktree_state(info.path, base_ref="origin/main")
    assert inspection.state == WorktreeState.COMPLETED
    assert inspection.ahead_count == 1
    assert inspection.dirty is False
    assert inspection.resolved_base_ref == "origin/main"

    remove_worktree(repo, info.path, branch="agent/issue-1")


def test_inspect_worktree_state_partial_dirty(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    info = create_worktree(repo, "agent/issue-2", base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")
    (info.path / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

    inspection = inspect_worktree_state(info.path, base_ref="origin/main")
    assert inspection.state == WorktreeState.PARTIAL
    assert inspection.dirty is True

    remove_worktree(repo, info.path, branch="agent/issue-2")


def test_inspect_worktree_state_completed_ignores_injected_prompts(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    config = OrchestratorConfig()
    info = create_worktree(repo, "agent/issue-381", base_ref="origin/main", config=config)

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")

    for injected in config.dispatch.injected_paths:
        prompt = info.path / injected
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("injected prompt", encoding="utf-8")

    inspection = inspect_worktree_state(
        info.path,
        base_ref="origin/main",
        injected_paths=config.dispatch.injected_paths,
    )
    assert inspection.state == WorktreeState.COMPLETED
    assert inspection.ahead_count == 1
    assert inspection.dirty is False

    remove_worktree(repo, info.path, branch="agent/issue-381")


def test_inspect_worktree_state_completed_ignores_tracked_injected_prompts(
    tmp_path: Path,
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    config = OrchestratorConfig()
    info = create_worktree(repo, "agent/issue-381-tracked", base_ref="origin/main", config=config)

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")

    prompt = info.path / config.dispatch.injected_paths[0]
    prompt.write_text("original prompt", encoding="utf-8")
    _git(info.path, "add", str(prompt))
    _git(info.path, "commit", "-m", "track prompt")
    prompt.write_text("rewritten prompt", encoding="utf-8")

    inspection = inspect_worktree_state(
        info.path,
        base_ref="origin/main",
        injected_paths=config.dispatch.injected_paths,
    )
    assert inspection.state == WorktreeState.COMPLETED
    assert inspection.ahead_count == 2
    assert inspection.dirty is False

    remove_worktree(repo, info.path, branch="agent/issue-381-tracked")


def test_inspect_worktree_state_partial_with_worker_changes_and_injected(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    config = OrchestratorConfig()
    info = create_worktree(repo, "agent/issue-381", base_ref="origin/main", config=config)

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")

    for injected in config.dispatch.injected_paths:
        prompt = info.path / injected
        prompt.parent.mkdir(parents=True, exist_ok=True)
        prompt.write_text("injected prompt", encoding="utf-8")

    (info.path / "worker-change.txt").write_text("worker work\n", encoding="utf-8")

    inspection = inspect_worktree_state(
        info.path,
        base_ref="origin/main",
        injected_paths=config.dispatch.injected_paths,
    )
    assert inspection.state == WorktreeState.PARTIAL
    assert inspection.dirty is True

    remove_worktree(repo, info.path, branch="agent/issue-381")


def test_inspect_worktree_state_no_commits(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    info = create_worktree(repo, "agent/issue-3", base_ref="origin/main")

    inspection = inspect_worktree_state(info.path, base_ref="origin/main")
    assert inspection.state == WorktreeState.NO_COMMITS
    assert inspection.ahead_count == 0
    assert inspection.dirty is False

    remove_worktree(repo, info.path, branch="agent/issue-3")


def test_inspect_worktree_state_unknown_missing_path(tmp_path: Path) -> None:
    inspection = inspect_worktree_state(tmp_path / "does-not-exist")
    assert inspection.state == WorktreeState.UNKNOWN
    assert inspection.error is not None


def test_inspect_worktree_state_empty_path_returns_unknown(tmp_path: Path) -> None:
    import os

    old_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        inspection = inspect_worktree_state(Path(""))
    finally:
        os.chdir(old_cwd)
    assert inspection.state == WorktreeState.UNKNOWN
    assert inspection.error is not None
    assert "empty" in inspection.error


def test_inspect_worktree_state_empty_path_short_circuits_before_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    (repo / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git(repo, "add", "extra.txt")
    _git(repo, "commit", "-m", "ahead of origin/main")
    monkeypatch.chdir(repo)

    inspection = inspect_worktree_state(Path(""))
    assert inspection.state == WorktreeState.UNKNOWN
    assert inspection.error is not None
    assert "empty" in inspection.error
