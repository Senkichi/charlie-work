from __future__ import annotations

import os
from pathlib import Path

import pytest

import charlie_work.worktree as worktree
from _git_probe_faults import TIMEOUT, fault_operation, matches
from _worktree_fixtures import (
    _clone_repo,
    _git,
    _init_repo,
    _reject_pushes,
    _seed_diverged_branch,
)
from charlie_work.subprocess_runner import RunResult
from _worktree_shared_fixtures import _init_repo_with_remote
from charlie_work.worktree import (
    OPERATOR_MARKER_KIND,
    OPERATOR_MARKER_SESSION_ID,
    SalvagePushResult,
    create_worktree,
    push_branch,
    remove_worktree,
    salvage_push_stranded_commits,
    write_worktree_marker,
)


def test_push_branch_publishes_and_verifies(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    info = create_worktree(repo, "agent/issue-4", base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit")

    ok, error = push_branch(repo, "agent/issue-4", worktree_path=info.path)
    assert ok, error

    remote_refs = _git(remote, "show-ref")
    assert "agent/issue-4" in remote_refs.stdout

    remove_worktree(repo, info.path, branch="agent/issue-4")


def test_push_branch_rejects_invalid_ref_name(tmp_path: Path) -> None:
    ok, error = push_branch(tmp_path, "--exec=foo")
    assert not ok
    assert error is not None
    assert "not a valid git ref name" in error


def test_salvage_push_stranded_fast_forward(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a1"
    info = create_worktree(repo, branch, base_ref="origin/main")

    ok, error = push_branch(repo, branch, worktree_path=info.path)
    assert ok, error
    old_remote_sha = _git(remote, "rev-parse", branch).stdout.strip()

    for name in ("first.txt", "second.txt"):
        (info.path / name).write_text(f"{name}\n", encoding="utf-8")
        _git(info.path, "add", name)
        _git(info.path, "commit", "-m", f"add {name}")
    local_tip = _git(info.path, "rev-parse", "HEAD").stdout.strip()

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert isinstance(result, SalvagePushResult)
    assert result.pushed is True
    assert result.skip_reason is None
    assert result.error is None
    assert result.old_remote_sha == old_remote_sha
    assert result.new_remote_sha == local_tip
    assert result.commit_count == 2

    assert _git(remote, "rev-parse", branch).stdout.strip() == local_tip


def test_salvage_push_diverged_leaves_remote_untouched(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a2"
    info = create_worktree(repo, branch, base_ref="origin/main")
    ok, error = push_branch(repo, branch, worktree_path=info.path)
    assert ok, error
    old_remote_sha = _git(remote, "rev-parse", branch).stdout.strip()

    (info.path / "local.txt").write_text("local\n", encoding="utf-8")
    _git(info.path, "add", "local.txt")
    _git(info.path, "commit", "-m", "local unpushed commit")

    other_clone = tmp_path / "other-clone"
    _clone_repo(remote, other_clone)
    _git(other_clone, "checkout", branch)
    (other_clone / "remote.txt").write_text("remote\n", encoding="utf-8")
    _git(other_clone, "add", "remote.txt")
    _git(other_clone, "commit", "-m", "remote sibling commit")
    _git(other_clone, "push", "origin", branch)

    _git(info.path, "fetch", "origin", branch)

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is False
    assert result.skip_reason == "diverged"
    assert result.error is None
    assert result.old_remote_sha != old_remote_sha
    assert _git(remote, "rev-parse", branch).stdout.strip() == result.old_remote_sha


def test_salvage_push_remote_head_not_local(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a3"
    info = create_worktree(repo, branch, base_ref="origin/main")
    ok, error = push_branch(repo, branch, worktree_path=info.path)
    assert ok, error

    (info.path / "local.txt").write_text("local\n", encoding="utf-8")
    _git(info.path, "add", "local.txt")
    _git(info.path, "commit", "-m", "local unpushed commit")

    other_clone = tmp_path / "other-clone"
    _clone_repo(remote, other_clone)
    _git(other_clone, "checkout", branch)
    (other_clone / "remote.txt").write_text("remote\n", encoding="utf-8")
    _git(other_clone, "add", "remote.txt")
    _git(other_clone, "commit", "-m", "remote sibling commit")
    _git(other_clone, "push", "origin", branch)

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is False
    assert result.skip_reason == "remote_head_not_local"
    assert result.error is None


def test_salvage_push_up_to_date_skips(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a4"
    info = create_worktree(repo, branch, base_ref="origin/main")
    ok, error = push_branch(repo, branch, worktree_path=info.path)
    assert ok, error
    remote_sha = _git(remote, "rev-parse", branch).stdout.strip()

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is False
    assert result.skip_reason == "up_to_date"
    assert result.old_remote_sha == remote_sha
    assert _git(remote, "rev-parse", branch).stdout.strip() == remote_sha


def test_salvage_push_never_pushed_creates_branch(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a5"
    info = create_worktree(repo, branch, base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit, never pushed")
    local_tip = _git(info.path, "rev-parse", "HEAD").stdout.strip()

    show_ref_before = _git(remote, "show-ref")
    assert branch not in show_ref_before.stdout

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is True
    assert result.skip_reason is None
    assert result.old_remote_sha is None
    assert result.new_remote_sha == local_tip
    assert result.commit_count == 1
    assert _git(remote, "rev-parse", branch).stdout.strip() == local_tip


def test_salvage_push_never_pushed_no_commits_beyond_base_skips(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a6"
    info = create_worktree(repo, branch, base_ref="origin/main")

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is False
    assert result.skip_reason == "no_commits_beyond_base"
    show_ref_after = _git(remote, "show-ref")
    assert branch not in show_ref_after.stdout


def test_salvage_push_no_worktree_skips(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    missing_path = tmp_path / "does-not-exist"

    result = salvage_push_stranded_commits(repo, "agent/issue-1248-a7", missing_path)

    assert result.pushed is False
    assert result.skip_reason == "no_worktree"


def test_salvage_push_live_writer_marker_skips(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a8-worker"
    info = create_worktree(repo, branch, base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit, never pushed")

    write_worktree_marker(info.path, os.getpid(), "worker-session-1", kind="worker")

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is False
    assert result.skip_reason == "live_writer_marker"
    show_ref_after = _git(remote, "show-ref")
    assert branch not in show_ref_after.stdout


def test_salvage_push_operator_claimed_marker_skips(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1248-a8-operator"
    info = create_worktree(repo, branch, base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit, never pushed")

    write_worktree_marker(
        info.path, os.getpid(), OPERATOR_MARKER_SESSION_ID, kind=OPERATOR_MARKER_KIND
    )

    result = salvage_push_stranded_commits(repo, branch, info.path)

    assert result.pushed is False
    assert result.skip_reason == "operator_claimed"
    show_ref_after = _git(remote, "show-ref")
    assert branch not in show_ref_after.stdout


def test_push_branch_dry_run_does_not_push(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1326-push-dry"
    info = create_worktree(repo, branch, base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "feature commit, never pushed")
    local_tip = _git(info.path, "rev-parse", "HEAD").stdout.strip()

    show_ref_before = _git(remote, "show-ref")
    assert branch not in show_ref_before.stdout

    ok, error = push_branch(repo, branch, worktree_path=info.path, dry_run=True)

    assert ok is True
    assert error is None

    show_ref_after = _git(remote, "show-ref")
    assert branch not in show_ref_after.stdout
    assert _git(info.path, "rev-parse", "HEAD").stdout.strip() == local_tip


def test_salvage_push_stranded_commits_dry_run_does_not_push(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    branch = "agent/issue-1326-salvage-dry"
    info = create_worktree(repo, branch, base_ref="origin/main")

    (info.path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(info.path, "add", "feature.txt")
    _git(info.path, "commit", "-m", "stranded commit, never pushed")
    local_tip = _git(info.path, "rev-parse", "HEAD").stdout.strip()

    show_ref_before = _git(remote, "show-ref")
    assert branch not in show_ref_before.stdout

    result = salvage_push_stranded_commits(repo, branch, info.path, dry_run=True)

    assert isinstance(result, SalvagePushResult)
    assert result.pushed is True
    assert result.error is None
    assert result.new_remote_sha == local_tip

    show_ref_after = _git(remote, "show-ref")
    assert branch not in show_ref_after.stdout


@pytest.fixture(autouse=True)
def _no_git_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("charlie_work.git_retry.time.sleep", lambda _seconds: None)


def _clone_with_branch(root: Path) -> tuple[Path, Path]:
    remote = root / "remote.git"
    _init_repo(remote, bare=True)
    repo = root / "repo"
    _clone_repo(remote, repo)
    _seed_diverged_branch(repo, "agent/p")
    return remote, repo


@pytest.mark.parametrize(
    "arrangement",
    [
        "unfaulted",
        "rejected_by_remote_hook",
        "push_timeout",
        "readback_timeout",
        "readback_exit_128",
        "readback_other_sha",
        "readback_empty",
    ],
    ids=[
        "unfaulted",
        "rejected_by_remote_hook",
        "push_timeout",
        "readback_timeout",
        "readback_exit_128",
        "readback_other_sha",
        "readback_empty",
    ],
)
def test_push_branch_text(
    arrangement: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote, repo = _clone_with_branch(tmp_path)
    seen: list[list[str]] = []
    if arrangement == "rejected_by_remote_hook":
        _reject_pushes(remote)
    elif arrangement == "push_timeout":
        seen = fault_operation(monkeypatch, worktree, "push_origin", TIMEOUT)
    elif arrangement == "readback_timeout":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(
                returncode=None,
                stdout="",
                stderr="",
                timed_out=True,
                error="command timed out after 20s",
            ),
        )
    elif arrangement == "readback_exit_128":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: Authentication failed for 'origin'",
                error="command exited 128",
            ),
        )
    elif arrangement == "readback_other_sha":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(
                returncode=0,
                stdout="f" * 40 + "\trefs/heads/agent/p\n",
                stderr="",
            ),
        )
    elif arrangement == "readback_empty":
        seen = fault_operation(
            monkeypatch,
            worktree,
            "ls_remote_origin",
            RunResult(returncode=0, stdout="", stderr=""),
        )

    ok, error = worktree.push_branch(repo, "agent/p")

    if arrangement == "unfaulted":
        assert (ok, error) == (True, None)
    elif arrangement == "rejected_by_remote_hook":
        assert (ok, error) == (False, "command exited 1")
    elif arrangement == "push_timeout":
        assert (ok, error) == (False, "command timed out after 60s")
    elif arrangement == "readback_timeout":
        assert (ok, error) == (False, "command timed out after 20s")
        readbacks = [argv for argv in seen if matches("ls_remote_origin", argv)]
        assert len(readbacks) == 2
    elif arrangement == "readback_exit_128":
        assert (ok, error) == (False, "command exited 128")
    elif arrangement == "readback_other_sha":
        assert (ok, error) == (
            False,
            "remote branch agent/p does not match local tip after push",
        )
    else:
        assert (ok, error) == (False, "remote branch agent/p not found after push")
