"""``_resolve_default_branch_ref`` reads ``git remote get-url origin`` three ways.

Exit 0 means origin is configured (resolve ``origin/<default>``), exit 2 means
there is no remote named origin (a pure-local repository, answered ``"HEAD"``),
and every other outcome (another exit code, a timeout, a spawn error) means
the question could not be answered. The last case must raise ``RuntimeError``
and never answer ``"HEAD"``: basing a fresh Worker branch on the operator
checkout's local HEAD is how unpublished operator commits shipped in Worker
pull requests (issue 239).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _clone_repo, _init_repo
from charlie_work import worktree
from charlie_work.subprocess_runner import RunResult

_GET_URL = ["git", "remote", "get-url", "origin"]


def _clone_with_origin_head(tmp_path: Path) -> Path:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo_root = tmp_path / "repo"
    _clone_repo(remote_repo, repo_root)
    subprocess.run(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo_root


def _fault_get_url(monkeypatch: pytest.MonkeyPatch, faulted: RunResult) -> list[list[str]]:
    """Answer ``git remote get-url origin`` with ``faulted``; run every other argv for real."""
    real_run = worktree.run_captured
    seen: list[list[str]] = []

    def _run(command: list[str], *args: object, **kwargs: object) -> RunResult:
        seen.append(list(command))
        if list(command) == _GET_URL:
            return faulted
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", _run)
    return seen


_FAULTS = {
    "timeout": RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 60s",
    ),
    "exit_128": RunResult(
        returncode=128,
        stdout="",
        stderr="fatal: Unable to create '.git/index.lock': File exists.",
        error="command exited 128",
    ),
    "spawn_error": RunResult(
        returncode=None,
        stdout="",
        stderr="",
        error="[WinError 2] The system cannot find the file specified",
    ),
}


@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_get_url_fault_raises_instead_of_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    repo_root = _clone_with_origin_head(tmp_path)
    seen = _fault_get_url(monkeypatch, _FAULTS[fault])

    with pytest.raises(RuntimeError) as excinfo:
        worktree._resolve_default_branch_ref(repo_root)

    assert _GET_URL in seen
    assert "remote get-url origin" in str(excinfo.value)


def test_get_url_fault_message_carries_git_error_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = _clone_with_origin_head(tmp_path)
    _fault_get_url(monkeypatch, _FAULTS["exit_128"])

    with pytest.raises(RuntimeError) as excinfo:
        worktree._resolve_default_branch_ref(repo_root)

    assert "index.lock" in str(excinfo.value)


def test_get_url_exit_2_still_answers_head(tmp_path: Path) -> None:
    """A repository with no remote named origin (git exits 2) stays a pure-local repo."""
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    probe = subprocess.run(_GET_URL, cwd=repo_root, capture_output=True, text=True, check=False)
    assert probe.returncode == 2

    assert worktree._resolve_default_branch_ref(repo_root) == "HEAD"


def test_get_url_exit_0_still_resolves_origin_default(tmp_path: Path) -> None:
    repo_root = _clone_with_origin_head(tmp_path)

    assert worktree._resolve_default_branch_ref(repo_root) == "origin/main"
