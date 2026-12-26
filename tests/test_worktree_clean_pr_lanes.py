from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

from _worktree_fixtures import _FakeGH, _git, _init_repo
from _worktree_shared_fixtures import _init_repo_with_remote, _make_state, _create_shared_venv
from charlie_work.config import DevinConfig, OrchestratorConfig
from charlie_work.process_utils import get_process_start_time
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import (
    _default_worktrees_dir,
    clean_worktrees,
    create_worktree,
    push_branch,
)


def test_clean_worktrees_skips_open_pr(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-8-open", base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=8, pr_number=108, status="open")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="OPEN"),
    )

    assert len(result.data["removed"]) == 0
    assert len(result.data["skipped"]) == 1
    assert "not merged" in result.data["skipped"][0]["reason"].lower()
    assert info.path.exists()


def test_clean_worktrees_removes_closed_unmerged_pr_with_nothing_to_lose(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-9-closed", base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=9, pr_number=109, status="closed")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="CLOSED", merged_at=None),
    )

    assert result.ok is True, result.message
    assert result.data["skipped"] == []
    assert len(result.data["removed"]) == 1
    assert result.data["removed"][0]["issue_number"] == 9
    assert not info.path.exists()


def test_clean_worktrees_skips_closed_unmerged_pr_on_probe_failure(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    branch_name = "agent/issue-11-closed-probe-fail"
    info = create_worktree(repo_root, branch_name, base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=11, pr_number=111, status="closed")

    import charlie_work.worktree

    original_run_captured = charlie_work.worktree.run_captured

    def mock_run_captured(*args: object, **kwargs: object) -> object:
        if (
            isinstance(args[0], list)
            and args[0] == ["git", "rev-parse", "--verify", "-q", "HEAD"]
            and Path(kwargs.get("cwd", "")) == info.path
        ):
            return RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: not a git repository (or any of the parent directories): .git",
                error="command exited 128",
            )
        return original_run_captured(*args, **kwargs)

    charlie_work.worktree.run_captured = mock_run_captured
    try:
        result = clean_worktrees(
            repo_root,
            worktrees_dir,
            state,
            config,
            _FakeGH(pr_state="CLOSED", merged_at=None),
        )
    finally:
        charlie_work.worktree.run_captured = original_run_captured

    assert result.ok is True, result.message
    assert result.data["removed"] == []
    assert len(result.data["skipped"]) == 1
    assert "safety probe failed" in result.data["skipped"][0]["reason"]
    assert info.path.exists()


def test_clean_worktrees_skips_closed_pr_with_merged_at_set(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-10-closed-merged-at", base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=10, pr_number=110, status="closed")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="CLOSED"),
    )

    assert result.ok is True, result.message
    assert result.data["removed"] == []
    assert len(result.data["skipped"]) == 1
    assert "not merged" in result.data["skipped"][0]["reason"]
    assert info.path.exists()


def test_clean_worktrees_removes_closed_unmerged_pr_with_fully_pushed_branch(
    tmp_path: Path,
) -> None:
    remote, repo_root = _init_repo_with_remote(tmp_path)
    (repo_root / "src" / "charlie_work").mkdir(parents=True)
    (repo_root / "src" / "charlie_work" / "__init__.py").write_text("", encoding="utf-8")
    _git(repo_root, "add", "src/charlie_work/__init__.py")
    _git(repo_root, "commit", "-m", "add charlie_work")
    _git(repo_root, "push", "origin", "main")
    _create_shared_venv(repo_root, pth_target=repo_root / "src")

    branch_name = "agent/issue-12-closed-pushed"
    info = create_worktree(repo_root, branch_name, base_ref="origin/main")
    (info.path / "feature.txt").write_text("work later superseded\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "work for issue 12, later superseded")
    push_ok, push_error = push_branch(repo_root, branch_name, worktree_path=info.path)
    assert push_ok, push_error

    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig(devin=DevinConfig(venv_source="shared-venv"))
    state = _make_state(issue_number=12, pr_number=112, status="closed")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="CLOSED", merged_at=None),
    )

    assert result.ok is True, result.message
    assert result.data["skipped"] == []
    assert len(result.data["removed"]) == 1
    assert not info.path.exists()


def test_clean_worktrees_skips_closed_unmerged_pr_with_unpushed_commits(
    tmp_path: Path,
) -> None:
    remote, repo_root = _init_repo_with_remote(tmp_path)
    (repo_root / "src" / "charlie_work").mkdir(parents=True)
    (repo_root / "src" / "charlie_work" / "__init__.py").write_text("", encoding="utf-8")
    _git(repo_root, "add", "src/charlie_work/__init__.py")
    _git(repo_root, "commit", "-m", "add charlie_work")
    _git(repo_root, "push", "origin", "main")

    branch_name = "agent/issue-13-closed-unpushed"
    info = create_worktree(repo_root, branch_name, base_ref="origin/main")
    (info.path / "feature.txt").write_text("pushed work\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "pushed work for issue 13")
    push_ok, push_error = push_branch(repo_root, branch_name, worktree_path=info.path)
    assert push_ok, push_error

    (info.path / "orphaned.txt").write_text("never pushed\n", encoding="utf-8")
    _git(info.path, "add", "orphaned.txt")
    _git(info.path, "commit", "-m", "abandoned work, never pushed")

    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=13, pr_number=113, status="closed")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="CLOSED", merged_at=None),
    )

    assert result.data["removed"] == []
    assert len(result.data["skipped"]) == 1
    reason = result.data["skipped"][0]["reason"].lower()
    assert "closed-unmerged pr" in reason
    assert "not on remote branch" in reason
    assert info.path.exists()


def test_clean_worktrees_skips_closed_unmerged_pr_with_dirty_worktree(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-14-closed-dirty", base_ref="HEAD")
    (info.path / "dirty_file.txt").write_text("local changes", encoding="utf-8")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=14, pr_number=114, status="closed")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="CLOSED", merged_at=None),
    )

    assert result.data["removed"] == []
    assert len(result.data["skipped"]) == 1
    assert "uncommitted" in result.data["skipped"][0]["reason"].lower()
    assert info.path.exists()


def test_clean_worktrees_skips_closed_unmerged_pr_with_live_worker(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-15-closed-live", base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    issue_state = {
        "number": 15,
        "worker_pid": os.getpid(),
        "worker_process_start_time": get_process_start_time(os.getpid()),
        "started_at": datetime.now(UTC).isoformat(),
    }
    state = _make_state(issue_number=15, pr_number=115, status="closed")
    state["issues"]["15"] = issue_state

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="CLOSED", merged_at=None),
    )

    assert result.ok is True
    assert result.data["removed"] == []
    assert len(result.data["skipped"]) == 1
    assert "live" in result.data["skipped"][0]["reason"].lower()
    assert info.path.exists()


def test_clean_worktrees_state_json_merged_alone_is_not_sufficient(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-10-stale-state", base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=10, pr_number=110, status="merged")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(pr_state="OPEN"),
    )

    assert len(result.data["removed"]) == 0
    assert len(result.data["skipped"]) == 1
    reason = result.data["skipped"][0]["reason"].lower()
    assert "state.json" in reason
    assert "gh pr view" in reason
    assert info.path.exists()


def test_clean_worktrees_gh_unavailable_fails_closed(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    info = create_worktree(repo_root, "agent/issue-11-gh-down", base_ref="HEAD")
    worktrees_dir = _default_worktrees_dir(repo_root)
    config = OrchestratorConfig()
    state = _make_state(issue_number=11, pr_number=111, status="merged")

    result = clean_worktrees(
        repo_root,
        worktrees_dir,
        state,
        config,
        _FakeGH(available=False, error="gh: network is unreachable"),
    )

    assert len(result.data["removed"]) == 0
    assert len(result.data["skipped"]) == 1
    reason = result.data["skipped"][0]["reason"]
    assert "unavailable" in reason.lower() or "cannot confirm" in reason.lower()
    assert "network is unreachable" in reason
    assert info.path.exists()
