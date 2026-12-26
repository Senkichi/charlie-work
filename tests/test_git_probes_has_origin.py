from __future__ import annotations

from pathlib import Path

import pytest

import charlie_work.main_sync_git as main_sync_git
import charlie_work.worktree as worktree
from _worktree_fixtures import _init_bare_remote_and_clone, _init_repo
from charlie_work import git_probes
from charlie_work.subprocess_runner import RunResult

_GET_URL = ["git", "remote", "get-url", "origin"]
_TIMEOUT = RunResult(
    returncode=None,
    timed_out=True,
    error="command timed out after 60s",
    stdout="",
    stderr="",
)
_SPAWN_ERROR = RunResult(
    returncode=None,
    error="[WinError 2] The system cannot find the file specified",
    stdout="",
    stderr="",
)


def test_has_origin_yes_on_a_clone(tmp_path: Path) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)

    answer = git_probes.has_origin(repo)

    assert answer.yes is True


def test_has_origin_no_without_origin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    answer = git_probes.has_origin(repo)

    assert answer.no is True
    assert answer.failure is None


def test_has_origin_inconclusive_outside_a_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    answer = git_probes.has_origin(plain)

    assert answer.inconclusive is True
    assert answer.failure is not None
    assert answer.failure.stage == "get_url"


def test_has_origin_inconclusive_on_timeout_and_spawn_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    for fault, expect_timed_out in ((_TIMEOUT, True), (_SPAWN_ERROR, False)):
        answer = git_probes.has_origin(
            repo,
            via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: fault),
        )

        assert answer.inconclusive is True
        assert answer.failure is not None
        assert answer.failure.stage == "get_url"
        assert answer.failure.timed_out is expect_timed_out


def test_has_origin_sends_one_call_with_cwd_and_timeout_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake(command: list[str], **kwargs: object) -> RunResult:
        calls.append((list(command), dict(kwargs)))
        return RunResult(returncode=0, stdout="origin\n", stderr="")

    via = git_probes.GitExec(run=fake, local_seconds=23)
    answer = git_probes.has_origin(repo, via=via)

    assert answer.yes is True
    assert calls == [(_GET_URL, {"cwd": repo, "timeout_seconds": via.local_seconds})]


def test_has_origin_wrappers_keep_their_bool_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote, repo = _init_bare_remote_and_clone(tmp_path)

    real_worktree_run = worktree.run_captured

    def worktree_fake(command: list[str], *args: object, **kwargs: object) -> RunResult:
        if list(command) == _GET_URL:
            return _TIMEOUT
        return real_worktree_run(command, *args, **kwargs)

    monkeypatch.setattr(worktree, "run_captured", worktree_fake)
    assert worktree._has_origin_remote(repo) is False

    real_main_sync_run = main_sync_git.run_captured

    def main_sync_fake(command: list[str], *args: object, **kwargs: object) -> RunResult:
        if list(command) == _GET_URL:
            return _TIMEOUT
        return real_main_sync_run(command, *args, **kwargs)

    monkeypatch.setattr(main_sync_git, "run_captured", main_sync_fake)
    assert main_sync_git.has_origin(repo) is False


def test_has_origin_result_refuses_bool(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    with pytest.raises(TypeError):
        bool(git_probes.has_origin(repo))
