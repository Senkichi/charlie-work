"""Decision-table coverage for the worktree commit-count probe sites."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import charlie_work.git_probes as git_probes
import charlie_work.worktree as worktree
from _worktree_fixtures import (
    _clone_with_pushed_branch,
    _git,
    _wt_scratch as _register_wt_scratch,  # noqa: F401 - registers the wt_scratch fixture
)
from charlie_work.worktree import (
    create_worktree,
    remote_branch_ahead_count,
    salvage_push_stranded_commits,
    worktree_ahead_of_sha,
)

_COUNT_ERROR_MERGE_BASE = "merge base exploded"
_COUNT_ERROR_REV_LIST = "rev-list exploded"


def _failure(
    stage: str, error_text: str, unparsed_output: str | None = None
) -> git_probes.ProbeFailure:
    return git_probes.ProbeFailure(
        stage=stage,
        timed_out=False,
        error_text=error_text,
        message=error_text,
        unparsed_output=unparsed_output,
    )


def _count_answer(kind: str) -> git_probes.CommitCount:
    if kind == "zero":
        return git_probes.CommitCount(0)
    if kind == "positive":
        return git_probes.CommitCount(3)
    if kind == "merge-base-inconclusive":
        return git_probes.CommitCount(
            None,
            failure=_failure("merge_base", _COUNT_ERROR_MERGE_BASE),
        )
    if kind == "rev-list-inconclusive":
        return git_probes.CommitCount(
            None,
            failure=_failure("rev_list", _COUNT_ERROR_REV_LIST),
        )
    if kind == "rev-list-non-integer":
        return git_probes.CommitCount(
            None,
            failure=_failure("rev_list", "non-integer output", unparsed_output="abc\n"),
        )
    raise ValueError(f"unknown count answer kind: {kind}")


_ProbeCall = tuple[Path, str, str, git_probes.GitExec]


def _recording_count(
    answer: git_probes.CommitCount,
) -> tuple[Callable[..., git_probes.CommitCount], list[_ProbeCall]]:
    calls: list[_ProbeCall] = []

    def fake(
        cwd: Path,
        first: str,
        second: str,
        *,
        via: git_probes.GitExec,
    ) -> git_probes.CommitCount:
        calls.append((cwd, first, second, via))
        return answer

    return fake, calls


def _assert_probe_called_with_worktree_git(calls: list[_ProbeCall]) -> None:
    assert len(calls) == 1
    assert calls[0][3] is worktree._GIT


def _commit_worktree_file(worktree_path: Path) -> None:
    (worktree_path / "work.txt").write_text("work\n", encoding="utf-8")
    _git(worktree_path, "add", "work.txt")
    _git(worktree_path, "commit", "-m", "stranded")


def _pushed_branch_worktree(root: Path) -> tuple[Path, str, Path, str]:
    branch = "agent/count-probe-pushed"
    _remote, repo = _clone_with_pushed_branch(root, branch)
    info = create_worktree(repo, branch, base_ref="HEAD", rework=True)
    base_sha = _git(info.path, "rev-parse", "HEAD").stdout.strip()
    _commit_worktree_file(info.path)
    return repo, branch, info.path, base_sha


def _unpushed_branch_worktree(root: Path) -> tuple[Path, str, Path]:
    _remote, repo = _clone_with_pushed_branch(root, "agent/count-probe-fixture-seed")
    branch = "agent/count-probe-unpushed"
    info = create_worktree(repo, branch, base_ref="origin/main")
    _commit_worktree_file(info.path)
    return repo, branch, info.path


_REMOTE_AHEAD_ROWS = [
    pytest.param("zero", (0, None), id="zero"),
    pytest.param("positive", (3, None), id="positive"),
    pytest.param(
        "merge-base-inconclusive",
        (None, f"merge-base failed: {_COUNT_ERROR_MERGE_BASE}"),
        id="merge-base-inconclusive",
    ),
    pytest.param(
        "rev-list-inconclusive",
        (None, f"rev-list failed: {_COUNT_ERROR_REV_LIST}"),
        id="rev-list-inconclusive",
    ),
    pytest.param(
        "rev-list-non-integer",
        (None, "rev-list returned non-integer: 'abc\\n'"),
        id="rev-list-non-integer",
    ),
]


@pytest.mark.parametrize(("answer_kind", "expected"), _REMOTE_AHEAD_ROWS)
def test_remote_ahead_count_maps_each_count_answer(
    answer_kind: str,
    expected: tuple[int | None, str | None],
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, branch, _worktree_path, _base_sha = _pushed_branch_worktree(wt_scratch)
    fake, calls = _recording_count(_count_answer(answer_kind))
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    result = remote_branch_ahead_count(repo, branch, "main")

    assert result == expected
    _assert_probe_called_with_worktree_git(calls)


@pytest.mark.parametrize(("answer_kind", "expected"), _REMOTE_AHEAD_ROWS)
def test_worktree_ahead_of_sha_maps_each_count_answer(
    answer_kind: str,
    expected: tuple[int | None, str | None],
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _repo, _branch, worktree_path, base_sha = _pushed_branch_worktree(wt_scratch)
    fake, calls = _recording_count(_count_answer(answer_kind))
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    result = worktree_ahead_of_sha(worktree_path, base_sha)

    assert result == expected
    _assert_probe_called_with_worktree_git(calls)


@pytest.mark.parametrize(
    ("answer_kind", "skip_reason", "commit_count"),
    [
        pytest.param("zero", "no_stranded_commits", None, id="zero"),
        pytest.param("positive", None, 3, id="positive"),
        pytest.param(
            "merge-base-inconclusive", "count_failed", None, id="merge-base-inconclusive"
        ),
        pytest.param("rev-list-inconclusive", "count_failed", None, id="rev-list-inconclusive"),
        pytest.param("rev-list-non-integer", "count_failed", None, id="rev-list-non-integer"),
    ],
)
def test_salvage_on_origin_count_maps_each_answer(
    answer_kind: str,
    skip_reason: str | None,
    commit_count: int | None,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, branch, worktree_path, _base_sha = _pushed_branch_worktree(wt_scratch)
    fake, calls = _recording_count(_count_answer(answer_kind))
    monkeypatch.setattr(git_probes, "count_commits", fake)

    result = salvage_push_stranded_commits(repo, branch, worktree_path, dry_run=True)

    assert result.skip_reason == skip_reason
    if commit_count is None:
        assert result.pushed is False
        assert result.commit_count is None
        assert result.old_remote_sha is not None
    else:
        assert result.pushed is True
        assert result.commit_count == commit_count
    _assert_probe_called_with_worktree_git(calls)


@pytest.mark.parametrize(
    ("answer_kind", "skip_reason", "commit_count"),
    [
        pytest.param("zero", "no_commits_beyond_base", None, id="zero"),
        pytest.param("positive", None, 3, id="positive"),
        pytest.param(
            "merge-base-inconclusive", "base_unresolvable", None, id="merge-base-inconclusive"
        ),
        pytest.param("rev-list-inconclusive", "count_failed", None, id="rev-list-inconclusive"),
        pytest.param("rev-list-non-integer", "count_failed", None, id="rev-list-non-integer"),
    ],
)
def test_salvage_not_on_origin_count_maps_each_answer(
    answer_kind: str,
    skip_reason: str | None,
    commit_count: int | None,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, branch, worktree_path = _unpushed_branch_worktree(wt_scratch)
    fake, calls = _recording_count(_count_answer(answer_kind))
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    result = salvage_push_stranded_commits(repo, branch, worktree_path, dry_run=True)

    assert result.skip_reason == skip_reason
    if commit_count is None:
        assert result.pushed is False
        assert result.commit_count is None
    else:
        assert result.pushed is True
        assert result.commit_count == commit_count
    _assert_probe_called_with_worktree_git(calls)
