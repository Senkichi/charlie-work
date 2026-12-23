from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _git, _init_repo
from charlie_work.worktree import (
    ReworkBranchConflictError,
    _merge_update_rework_branch,
)


def test_merge_update_rework_branch_restores_modified_launcher_owned_pr_body_and_retries(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / "PR_BODY.md").write_text("ancestor pr body v0\n", encoding="utf-8")
    _git(repo_root, "add", "PR_BODY.md")
    _git(repo_root, "commit", "-m", "add PR_BODY.md to ancestor")

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    (repo_root / "PR_BODY.md").write_text("main pr body v1\n", encoding="utf-8")
    _git(repo_root, "add", "PR_BODY.md")
    _git(repo_root, "commit", "-m", "base rewrites PR_BODY.md")

    _git(repo_root, "checkout", "feature")
    (repo_root / "PR_BODY.md").write_text("locally drafted pr body\n", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="charlie_work.worktree"):
        result = _merge_update_rework_branch(repo_root, repo_root, "feature", "main")

    assert result is None
    merge_head_check = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert merge_head_check.returncode != 0
    assert (repo_root / "PR_BODY.md").read_text(encoding="utf-8") == "main pr body v1\n"
    assert (repo_root / "work.txt").read_text(encoding="utf-8") == "worker output\n"
    assert any("PR_BODY.md" in record.getMessage() for record in caplog.records)


def test_merge_update_rework_branch_clears_untracked_launcher_owned_pr_body_and_retries(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    (repo_root / "PR_BODY.md").write_text("main pr body v1\n", encoding="utf-8")
    _git(repo_root, "add", "PR_BODY.md")
    _git(repo_root, "commit", "-m", "base adds tracked PR_BODY.md")

    _git(repo_root, "checkout", "feature")
    (repo_root / "PR_BODY.md").write_text("locally drafted pr body\n", encoding="utf-8")

    result = _merge_update_rework_branch(repo_root, repo_root, "feature", "main")

    assert result is None
    assert (repo_root / "PR_BODY.md").read_text(encoding="utf-8") == "main pr body v1\n"
    assert (repo_root / "work.txt").read_text(encoding="utf-8") == "worker output\n"


def test_merge_update_rework_branch_launcher_owned_dir_blocker_raises_pre_merge(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    (repo_root / ".devin" / "prompts").mkdir(parents=True)
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "main prompts v1\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "base adds tracked prompt under .devin")

    _git(repo_root, "checkout", "feature")
    (repo_root / ".devin" / "prompts").mkdir(parents=True)
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "local shim copy\n", encoding="utf-8"
    )

    with pytest.raises(ReworkBranchConflictError) as exc_info:
        _merge_update_rework_branch(repo_root, repo_root, "feature", "main")

    assert exc_info.value.stage == "pre_merge"
    assert ".devin/prompts/worker.md" in exc_info.value.conflicted_paths
    shim_copy = repo_root / ".devin" / "prompts" / "worker.md"
    assert shim_copy.read_text(encoding="utf-8") == "local shim copy\n"
