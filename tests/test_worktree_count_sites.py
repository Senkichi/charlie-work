"""Decision-table coverage for the worktree commit-count probe sites."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import charlie_work.git_probes as git_probes
import charlie_work.worktree as worktree
from _worktree_fixtures import (
    _clone_repo,
    _clone_with_pushed_branch,
    _git,
    _init_repo,
    _seed_diverged_branch,
    _wt_scratch as _register_wt_scratch,  # noqa: F401 - registers the wt_scratch fixture
)
from charlie_work.worktree import (
    WorktreeProbeFailedError,
    WorktreeState,
    _salvage_worktree,
    _worktree_refuse_to_reset_reason,
    create_worktree,
    inspect_worktree_state,
    remote_branch_ahead_count,
    salvage_push_stranded_commits,
    salvage_ref_for_branch,
    worktree_ahead_of_sha,
)

_COUNT_ERROR_MERGE_BASE = "merge base exploded"
_COUNT_ERROR_REV_LIST = "rev-list exploded"
_NON_INTEGER_OUTPUT = "abc\n"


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


def _count_answer(kind: str, *, positive_count: int = 3) -> git_probes.CommitCount:
    if kind == "zero":
        return git_probes.CommitCount(0)
    if kind == "positive":
        return git_probes.CommitCount(positive_count)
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
            failure=_failure(
                "rev_list", "non-integer output", unparsed_output=_NON_INTEGER_OUTPUT
            ),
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


def _recording_count_for_tip(
    answer: git_probes.CommitCount, branch_tip: str
) -> tuple[Callable[..., git_probes.CommitCount], list[_ProbeCall]]:
    calls: list[_ProbeCall] = []
    real = git_probes.commits_ahead

    def fake(
        cwd: Path,
        base: str,
        tip: str,
        *,
        via: git_probes.GitExec,
    ) -> git_probes.CommitCount:
        calls.append((cwd, base, tip, via))
        if tip == branch_tip:
            return answer
        return real(cwd, base, tip, via=via)

    return fake, calls


def _assert_probe_called_with_worktree_git(calls: list[_ProbeCall]) -> None:
    assert len(calls) == 1
    assert calls[0][3] is worktree._GIT


def _assert_tip_probe_called_with_worktree_git(calls: list[_ProbeCall], tip: str) -> None:
    assert len([call for call in calls if call[2] == tip]) == 1
    assert calls
    assert all(call[3] is worktree._GIT for call in calls)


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


_COUNT_KINDS = [
    "zero",
    "positive",
    "merge-base-inconclusive",
    "rev-list-inconclusive",
]


@pytest.mark.parametrize("answer_kind", _COUNT_KINDS, ids=_COUNT_KINDS)
def test_reset_guard_not_on_origin_count_maps_each_answer(
    answer_kind: str,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = wt_scratch / "repo"
    _init_repo(repo)
    branch = "agent/count-probe-reset-guard"
    tip = _seed_diverged_branch(repo, branch)
    fake, calls = _recording_count(_count_answer(answer_kind, positive_count=2))
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    if answer_kind == "rev-list-inconclusive":
        with pytest.raises(WorktreeProbeFailedError, match="rev-list --count"):
            _worktree_refuse_to_reset_reason(repo, branch, "main")
    else:
        reason = _worktree_refuse_to_reset_reason(repo, branch, "main")
        if answer_kind == "zero":
            assert reason is None
        elif answer_kind == "positive":
            assert reason is not None
            assert "2 local commit(s)" in reason
        else:
            assert reason == (
                "worktree has local commits not on remote branch "
                f"(refs/heads/{branch} @ {tip[:12]}); push to a "
                "salvage ref with: git push origin "
                f"{tip}:{salvage_ref_for_branch(branch)}"
            )
    _assert_probe_called_with_worktree_git(calls)


def _recovery_branch_without_worktree(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    _init_repo(repo)
    branch = "agent/count-probe-recovery-no-worktree"
    tip = _seed_diverged_branch(repo, branch)
    return repo, branch, tip


def _recovery_leftover_worktree(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    _init_repo(repo)
    branch = "agent/count-probe-recovery-leftover"
    info = create_worktree(repo, branch, base_ref="HEAD")
    _commit_worktree_file(info.path)
    tip = _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip()
    return repo, branch, tip


@pytest.mark.parametrize(
    "recovery_shape",
    ["branch-without-worktree", "leftover-worktree"],
    ids=["branch-without-worktree", "leftover-worktree"],
)
@pytest.mark.parametrize("answer_kind", _COUNT_KINDS, ids=_COUNT_KINDS)
def test_recovery_count_maps_each_answer(
    answer_kind: str,
    recovery_shape: str,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if recovery_shape == "branch-without-worktree":
        repo, branch, tip = _recovery_branch_without_worktree(wt_scratch)
    else:
        repo, branch, tip = _recovery_leftover_worktree(wt_scratch)
    fake, calls = _recording_count_for_tip(_count_answer(answer_kind), branch)
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    info = create_worktree(
        repo,
        branch,
        base_ref="HEAD",
        recovery={"branch_name": branch, "status": "dispatched"},
    )

    if answer_kind == "zero":
        assert info.reclaimed == "pruned"
    else:
        assert info.reclaimed != "pruned"
        assert _git(repo, "rev-parse", f"refs/heads/{branch}").stdout.strip() == tip
    _assert_tip_probe_called_with_worktree_git(calls, branch)


def _clean_master_default_worktree(root: Path) -> tuple[Path, str, Path]:
    remote = root / "remote"
    remote.mkdir()
    _git(remote, "init", "--initial-branch=master")
    _git(remote, "config", "user.email", "test@example.test")
    _git(remote, "config", "user.name", "Test User")
    (remote / "README.md").write_text("hello\n", encoding="utf-8")
    _git(remote, "add", "README.md")
    _git(remote, "commit", "-m", "initial commit")
    repo = root / "repo"
    _clone_repo(remote, repo)
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
    branch = "agent/count-probe-salvage"
    worktree_path = root / "salvage-worktree"
    _git(repo, "worktree", "add", "-b", branch, str(worktree_path), "origin/master")
    return repo, branch, worktree_path


@pytest.mark.parametrize("answer_kind", _COUNT_KINDS, ids=_COUNT_KINDS)
def test_salvage_worktree_count_maps_each_answer(
    answer_kind: str,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, branch, worktree_path = _clean_master_default_worktree(wt_scratch)
    fake, calls = _recording_count(_count_answer(answer_kind, positive_count=2))
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    salvage_ref = _salvage_worktree(repo, worktree_path, branch)

    if answer_kind in {"zero", "rev-list-inconclusive"}:
        assert salvage_ref is None
    else:
        assert salvage_ref is not None
        assert salvage_ref.startswith("salvage/")
    _assert_probe_called_with_worktree_git(calls)


@pytest.mark.parametrize(
    "answer_kind",
    [*_COUNT_KINDS, "rev-list-non-integer"],
    ids=[*_COUNT_KINDS, "rev-list-non-integer"],
)
def test_inspect_worktree_state_count_maps_each_answer(
    answer_kind: str,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _repo, _branch, worktree_path = _unpushed_branch_worktree(wt_scratch)
    fake, calls = _recording_count(_count_answer(answer_kind, positive_count=2))
    monkeypatch.setattr(git_probes, "commits_ahead", fake)

    inspection = inspect_worktree_state(worktree_path, base_ref="origin/main")

    if answer_kind == "zero":
        assert inspection.state == WorktreeState.NO_COMMITS
    elif answer_kind == "positive":
        assert inspection.state == WorktreeState.COMPLETED
        assert inspection.ahead_count == 2
    elif answer_kind == "merge-base-inconclusive":
        assert inspection.state == WorktreeState.UNKNOWN
        assert inspection.error == _COUNT_ERROR_MERGE_BASE
    elif answer_kind == "rev-list-inconclusive":
        assert inspection.state == WorktreeState.UNKNOWN
        assert inspection.error == _COUNT_ERROR_REV_LIST
    else:
        assert inspection.state == WorktreeState.UNKNOWN
        assert inspection.error == f"invalid rev-list count: {_NON_INTEGER_OUTPUT!r}"
    _assert_probe_called_with_worktree_git(calls)
