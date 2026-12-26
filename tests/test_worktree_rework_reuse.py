from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _clone_repo, _git, _init_repo
from _worktree_shared_fixtures import _force_capture_failure
from charlie_work.subprocess_runner import RunResult
from charlie_work import worktree as worktree_module
from charlie_work.worktree import (
    WorktreeUnsafeError,
    ReworkBranchConflictError,
    ReworkMergeConflict,
    _merge_update_rework_branch,
    create_worktree,
    list_worktrees,
    remove_worktree,
)


def test_rework_reuses_existing_worktree(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-1-rework"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    (info1.path / "file1.txt").write_text("original\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "file1.txt"],
        cwd=info1.path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "add file1"],
        cwd=info1.path,
        check=True,
        capture_output=True,
    )

    worktrees = list_worktrees(repo_root)
    assert any(
        wt.get("branch", "").endswith(f"/{branch_name}") or wt.get("branch") == branch_name
        for wt in worktrees
    )

    info2 = create_worktree(repo_root, branch_name, rework=True)

    assert info2.path == info1.path
    assert (info2.path / "file1.txt").read_text(encoding="utf-8") == "original\n"

    remove_worktree(repo_root, info1.path)


def test_rework_attaches_to_existing_branch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-2-reattach"
    subprocess.run(
        ["git", "branch", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    info = create_worktree(repo_root, branch_name, rework=True)

    assert info.branch == branch_name
    assert info.path.exists()
    result = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=info.path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == branch_name

    remove_worktree(repo_root, info.path)


def test_rework_merge_update_conflicts_with_local_base(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-rework-conflict-local"
    info1 = create_worktree(repo_root, branch_name, base_ref="")
    (info1.path / "file.txt").write_text("feature line\n", encoding="utf-8")
    _git(info1.path, "add", "file.txt")
    _git(info1.path, "commit", "-m", "add feature")
    pre_merge_head = _git(info1.path, "rev-parse", "HEAD").stdout.strip()

    _git(repo_root, "checkout", "main")
    (repo_root / "file.txt").write_text("main line\n", encoding="utf-8")
    _git(repo_root, "add", "file.txt")
    _git(repo_root, "commit", "-m", "advance main")

    info2 = create_worktree(repo_root, branch_name, rework=True, base_ref="")

    assert isinstance(info2.rework_conflict, ReworkMergeConflict)
    assert "file.txt" in info2.rework_conflict.conflicted_files
    assert info2.rework_conflict.base_branch == "main"

    post_merge_head = _git(info2.path, "rev-parse", "HEAD").stdout.strip()
    assert post_merge_head == pre_merge_head
    merge_head_check = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=info2.path,
        capture_output=True,
        text=True,
    )
    assert merge_head_check.returncode != 0

    remove_worktree(repo_root, info1.path)


def test_rework_merge_update_conflicts_with_remote_base(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-rework-conflict-remote"
    info1 = create_worktree(repo_root, branch_name, base_ref="")
    (info1.path / "file.txt").write_text("feature line\n", encoding="utf-8")
    _git(info1.path, "add", "file.txt")
    _git(info1.path, "commit", "-m", "add feature")
    _git(repo_root, "push", "origin", branch_name)
    pre_merge_head = _git(info1.path, "rev-parse", "HEAD").stdout.strip()

    _git(remote_repo, "checkout", "main")
    (remote_repo / "file.txt").write_text("main line\n", encoding="utf-8")
    _git(remote_repo, "add", "file.txt")
    _git(remote_repo, "commit", "-m", "advance main")
    _git(remote_repo, "checkout", branch_name)

    info2 = create_worktree(repo_root, branch_name, rework=True, base_ref="")

    assert isinstance(info2.rework_conflict, ReworkMergeConflict)
    assert "file.txt" in info2.rework_conflict.conflicted_files
    assert info2.rework_conflict.base_branch == "main"

    post_merge_head = _git(info2.path, "rev-parse", "HEAD").stdout.strip()
    assert post_merge_head == pre_merge_head
    merge_head_check = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=info2.path,
        capture_output=True,
        text=True,
    )
    assert merge_head_check.returncode != 0

    remove_worktree(repo_root, info1.path)


def test_merge_update_rework_branch_real_conflict_reports_conflicted_files(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "file.txt").write_text("feature line\n", encoding="utf-8")
    _git(repo_root, "add", "file.txt")
    _git(repo_root, "commit", "-m", "feature change")

    _git(repo_root, "checkout", "main")
    (repo_root / "file.txt").write_text("main line\n", encoding="utf-8")
    _git(repo_root, "add", "file.txt")
    _git(repo_root, "commit", "-m", "main change")

    _git(repo_root, "checkout", "feature")

    result = _merge_update_rework_branch(repo_root, repo_root, "feature", "main")

    assert isinstance(result, ReworkMergeConflict)
    assert result.conflicted_files
    assert "file.txt" in result.conflicted_files

    merge_head_check = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert merge_head_check.returncode != 0


def test_merge_update_rework_branch_abort_failure_still_raises_conflict_stage(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "file.txt").write_text("feature line\n", encoding="utf-8")
    _git(repo_root, "add", "file.txt")
    _git(repo_root, "commit", "-m", "feature change")

    _git(repo_root, "checkout", "main")
    (repo_root / "file.txt").write_text("main line\n", encoding="utf-8")
    _git(repo_root, "add", "file.txt")
    _git(repo_root, "commit", "-m", "main change")

    _git(repo_root, "checkout", "feature")

    original_run_captured = worktree_module.run_captured
    _MERGE_STDERR_MARKER = "SIMULATED_MERGE_STDERR_MARKER"

    def mock_run_captured(*args: object, **kwargs: object) -> object:
        if args and args[0] == ["git", "merge", "--no-edit", "main"]:
            real_result = original_run_captured(*args, **kwargs)
            return RunResult(
                returncode=real_result.returncode,
                stdout=real_result.stdout,
                stderr=_MERGE_STDERR_MARKER,
                timed_out=real_result.timed_out,
                error=real_result.error,
            )
        if args and args[0] == ["git", "merge", "--abort"]:
            return RunResult(
                returncode=1,
                stdout="",
                stderr="simulated abort failure",
                error="simulated abort failure",
            )
        return original_run_captured(*args, **kwargs)

    worktree_module.run_captured = mock_run_captured
    try:
        with pytest.raises(ReworkBranchConflictError) as exc_info:
            _merge_update_rework_branch(repo_root, repo_root, "feature", "main")
        assert exc_info.value.stage == "conflict"
        assert exc_info.value.conflicted_paths
        assert "file.txt" in exc_info.value.conflicted_paths
        assert exc_info.value.stderr == _MERGE_STDERR_MARKER

        merge_head_check = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert merge_head_check.returncode == 0
    finally:
        worktree_module.run_captured = original_run_captured
        subprocess.run(
            ["git", "merge", "--abort"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )


def test_rework_reuse_fetches_and_fast_forwards_to_origin_tip(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-1-rework-ff"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    (info1.path / "file1.txt").write_text("original\n", encoding="utf-8")
    _git(info1.path, "add", "file1.txt")
    _git(info1.path, "commit", "-m", "add file1")
    _git(repo_root, "push", "origin", branch_name)

    _git(remote_repo, "checkout", branch_name)
    (remote_repo / "file2.txt").write_text("remote change\n", encoding="utf-8")
    _git(remote_repo, "add", "file2.txt")
    _git(remote_repo, "commit", "-m", "add file2")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info2 = create_worktree(repo_root, branch_name, rework=True)

    assert info2.path == info1.path
    assert (info2.path / "file1.txt").read_text(encoding="utf-8") == "original\n"
    assert (info2.path / "file2.txt").read_text(encoding="utf-8") == "remote change\n"
    assert _git(info2.path, "rev-parse", "HEAD").stdout.strip() == remote_tip

    remove_worktree(repo_root, info1.path)


def test_rework_attach_fetches_to_origin_tip(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-2-attach-ff"
    _git(repo_root, "branch", branch_name)
    _git(repo_root, "push", "origin", branch_name)

    _git(remote_repo, "checkout", branch_name)
    (remote_repo / "file1.txt").write_text("remote change\n", encoding="utf-8")
    _git(remote_repo, "add", "file1.txt")
    _git(remote_repo, "commit", "-m", "add file1")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info = create_worktree(repo_root, branch_name, rework=True)

    assert info.branch == branch_name
    assert (info.path / "file1.txt").read_text(encoding="utf-8") == "remote change\n"
    assert _git(info.path, "rev-parse", "HEAD").stdout.strip() == remote_tip

    remove_worktree(repo_root, info.path)


def test_rework_fetch_failure_raises_when_origin_exists(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-3-fetch-fail"
    _git(repo_root, "branch", branch_name)
    _git(repo_root, "push", "origin", branch_name)

    _git(repo_root, "remote", "set-url", "origin", "file:///nonexistent/path")

    with pytest.raises(RuntimeError, match="Fetch failed for rework branch"):
        create_worktree(repo_root, branch_name, rework=True)


def test_rework_reuse_resets_on_non_ff_identical_patch_id(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-451-reuse-identical"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    (info1.path / "feature.txt").write_text("feature content\n", encoding="utf-8")
    _git(info1.path, "add", "feature.txt")
    _git(info1.path, "commit", "-m", "add feature")
    _git(repo_root, "push", "origin", branch_name)

    _git(remote_repo, "checkout", "main")
    (remote_repo / "base.txt").write_text("base v2\n", encoding="utf-8")
    _git(remote_repo, "add", "base.txt")
    _git(remote_repo, "commit", "-m", "advance main")
    _git(remote_repo, "checkout", branch_name)
    _git(remote_repo, "rebase", "main")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info2 = create_worktree(
        repo_root,
        branch_name,
        rework=True,
        base_ref="",
        issue_number=451,
    )

    assert info2.path == info1.path
    assert _git(info2.path, "rev-parse", "HEAD").stdout.strip() == remote_tip
    assert (info2.path / "feature.txt").read_text(encoding="utf-8") == "feature content\n"
    assert (info2.path / "base.txt").read_text(encoding="utf-8") == "base v2\n"
    assert info2.reclaimed == "reset-origin:identical-patch-id"
    assert info2.attempt_snapshot is not None
    assert info2.attempt_snapshot.ref_name is not None

    remove_worktree(repo_root, info1.path)


def test_rework_reuse_resets_on_non_ff_different_patch_id(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-451-reuse-different"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    (info1.path / "feature.txt").write_text("local version\n", encoding="utf-8")
    _git(info1.path, "add", "feature.txt")
    _git(info1.path, "commit", "-m", "add feature")
    _git(repo_root, "push", "origin", branch_name)

    _git(remote_repo, "checkout", "main")
    (remote_repo / "base.txt").write_text("base v2\n", encoding="utf-8")
    _git(remote_repo, "add", "base.txt")
    _git(remote_repo, "commit", "-m", "advance main")
    _git(remote_repo, "checkout", branch_name)
    _git(remote_repo, "rebase", "main")
    (remote_repo / "feature.txt").write_text("remote version\n", encoding="utf-8")
    _git(remote_repo, "add", "feature.txt")
    _git(remote_repo, "commit", "--amend", "-m", "add feature (remote)")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info2 = create_worktree(
        repo_root,
        branch_name,
        rework=True,
        base_ref="",
        issue_number=451,
    )

    assert info2.path == info1.path
    assert _git(info2.path, "rev-parse", "HEAD").stdout.strip() == remote_tip
    assert (info2.path / "feature.txt").read_text(encoding="utf-8") == "remote version\n"
    assert (info2.path / "base.txt").read_text(encoding="utf-8") == "base v2\n"
    assert info2.reclaimed == "reset-origin:different-patch-id"
    assert info2.attempt_snapshot is not None
    assert info2.attempt_snapshot.ref_name is not None

    remove_worktree(repo_root, info1.path)


def test_rework_reuse_refuses_non_ff_with_dirty_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-451-reuse-dirty"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    (info1.path / "feature.txt").write_text("feature content\n", encoding="utf-8")
    _git(info1.path, "add", "feature.txt")
    _git(info1.path, "commit", "-m", "add feature")
    _git(repo_root, "push", "origin", branch_name)

    (info1.path / "dirty.txt").write_text("uncommitted worker edit\n", encoding="utf-8")

    _git(remote_repo, "checkout", branch_name)
    (remote_repo / "feature.txt").write_text("remote version\n", encoding="utf-8")
    _git(remote_repo, "add", "feature.txt")
    _git(remote_repo, "commit", "--amend", "-m", "add feature (remote)")
    _git(remote_repo, "checkout", "main")

    _force_capture_failure(monkeypatch)
    with pytest.raises(WorktreeUnsafeError, match="worktree has uncommitted source work"):
        create_worktree(
            repo_root,
            branch_name,
            rework=True,
            base_ref="",
            issue_number=451,
        )

    assert info1.path.exists()
    assert (info1.path / "dirty.txt").read_text(encoding="utf-8") == "uncommitted worker edit\n"

    remove_worktree(repo_root, info1.path)


def test_rework_attach_resets_on_non_ff_identical_patch_id(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-451-attach-identical"
    _git(repo_root, "checkout", "-b", branch_name)
    (repo_root / "feature.txt").write_text("feature content\n", encoding="utf-8")
    _git(repo_root, "add", "feature.txt")
    _git(repo_root, "commit", "-m", "add feature")
    _git(repo_root, "push", "origin", branch_name)
    _git(repo_root, "checkout", "main")

    _git(remote_repo, "checkout", "main")
    (remote_repo / "base.txt").write_text("base v2\n", encoding="utf-8")
    _git(remote_repo, "add", "base.txt")
    _git(remote_repo, "commit", "-m", "advance main")
    _git(remote_repo, "checkout", branch_name)
    _git(remote_repo, "rebase", "main")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info = create_worktree(
        repo_root,
        branch_name,
        rework=True,
        base_ref="",
        issue_number=451,
    )

    assert info.branch == branch_name
    assert _git(info.path, "rev-parse", "HEAD").stdout.strip() == remote_tip
    assert (info.path / "feature.txt").read_text(encoding="utf-8") == "feature content\n"
    assert (info.path / "base.txt").read_text(encoding="utf-8") == "base v2\n"
    assert info.reclaimed == "reset-origin:identical-patch-id"
    assert info.attempt_snapshot is not None
    assert info.attempt_snapshot.ref_name is not None

    remove_worktree(repo_root, info.path)


def test_rework_attach_resets_on_non_ff_different_patch_id(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)

    branch_name = "agent/issue-451-attach-different"
    _git(repo_root, "checkout", "-b", branch_name)
    (repo_root / "feature.txt").write_text("local version\n", encoding="utf-8")
    _git(repo_root, "add", "feature.txt")
    _git(repo_root, "commit", "-m", "add feature")
    _git(repo_root, "push", "origin", branch_name)
    _git(repo_root, "checkout", "main")

    _git(remote_repo, "checkout", "main")
    (remote_repo / "base.txt").write_text("base v2\n", encoding="utf-8")
    _git(remote_repo, "add", "base.txt")
    _git(remote_repo, "commit", "-m", "advance main")
    _git(remote_repo, "checkout", branch_name)
    _git(remote_repo, "rebase", "main")
    (remote_repo / "feature.txt").write_text("remote version\n", encoding="utf-8")
    _git(remote_repo, "add", "feature.txt")
    _git(remote_repo, "commit", "--amend", "-m", "add feature (remote)")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info = create_worktree(
        repo_root,
        branch_name,
        rework=True,
        base_ref="",
        issue_number=451,
    )

    assert info.branch == branch_name
    assert _git(info.path, "rev-parse", "HEAD").stdout.strip() == remote_tip
    assert (info.path / "feature.txt").read_text(encoding="utf-8") == "remote version\n"
    assert (info.path / "base.txt").read_text(encoding="utf-8") == "base v2\n"
    assert info.reclaimed == "reset-origin:different-patch-id"
    assert info.attempt_snapshot is not None
    assert info.attempt_snapshot.ref_name is not None

    remove_worktree(repo_root, info.path)


def test_rework_reclaims_detached_worktree_at_target_path(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-9-x"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    _git(info1.path, "checkout", "--detach")

    worktrees = list_worktrees(repo_root)
    stale = next(wt for wt in worktrees if Path(wt["worktree"]) == info1.path)
    assert not stale.get("branch")

    info2 = create_worktree(repo_root, branch_name, rework=True)

    assert info2.path == info1.path
    assert info2.path.exists()
    current_branch = _git(info2.path, "branch", "--show-current").stdout.strip()
    assert current_branch == branch_name

    remove_worktree(repo_root, info2.path)


def test_rework_reclaim_refuses_dirty_detached_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-10-dirty-detach"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    _git(info1.path, "checkout", "--detach")
    (info1.path / "dirty.txt").write_text("uncommitted worker edit\n", encoding="utf-8")

    _force_capture_failure(monkeypatch)
    with pytest.raises(WorktreeUnsafeError, match="worktree has uncommitted source work"):
        create_worktree(repo_root, branch_name, rework=True)

    assert info1.path.exists()
    assert (info1.path / "dirty.txt").read_text(encoding="utf-8") == "uncommitted worker edit\n"

    remove_worktree(repo_root, info1.path)


def test_rework_reclaims_worktree_when_directory_deleted(tmp_path: Path) -> None:
    import shutil

    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch_name = "agent/issue-11-pruned-detach"
    info1 = create_worktree(repo_root, branch_name, base_ref="HEAD")
    _git(info1.path, "checkout", "--detach")
    shutil.rmtree(info1.path)

    info2 = create_worktree(repo_root, branch_name, rework=True)

    assert info2.path == info1.path
    assert info2.path.exists()
    current_branch = _git(info2.path, "branch", "--show-current").stdout.strip()
    assert current_branch == branch_name

    remove_worktree(repo_root, info2.path)
