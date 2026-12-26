"""Local git probe readings against real repositories and runner faults."""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path

import pytest

import charlie_work.subprocess_runner as subprocess_runner
from _git_probe_faults import EXIT_128, SPAWN_ERROR, TIMEOUT, matches
from _worktree_fixtures import _git, _init_repo, _seed_diverged_branch
from charlie_work import git_probes
from charlie_work.git_probes import Answer, CommitCount, DirtyPaths, ProbeFailure, RefTip, Tri
from charlie_work.subprocess_runner import RunResult, run_captured


def _repo_with_diverged_branch(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    _init_repo(repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    tip = _seed_diverged_branch(repo, "agent/probe")
    return repo, base, tip


def _never_called(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
    raise AssertionError(f"runner must not be called: {command}")


def _failure(stage: str = "rev_parse") -> ProbeFailure:
    return ProbeFailure(
        stage=stage,
        timed_out=False,
        error_text="simulated failure",
        message="git probe: simulated failure",
    )


@pytest.mark.parametrize(
    "arrangement",
    [
        "branch_present",
        "missing_branch",
        "unborn_head",
        "non_repository",
        "exit_128",
        "timeout",
        "spawn_error",
    ],
    ids=[
        "branch_present",
        "missing_branch",
        "unborn_head",
        "non_repository",
        "exit_128",
        "timeout",
        "spawn_error",
    ],
)
def test_ref_tip_reading(arrangement: str, tmp_path: Path) -> None:
    fault = {"exit_128": EXIT_128, "timeout": TIMEOUT, "spawn_error": SPAWN_ERROR}.get(arrangement)
    ref = "main"
    if arrangement == "unborn_head":
        cwd = tmp_path / "unborn"
        cwd.mkdir()
        _git(cwd, "init", "--initial-branch=main")
        ref = "HEAD"
    elif arrangement == "non_repository":
        cwd = tmp_path / "empty"
        cwd.mkdir()
    else:
        cwd = tmp_path / "repo"
        _init_repo(cwd)
    if arrangement == "missing_branch":
        ref = "missing-branch"

    via = git_probes.DEFAULT_EXEC
    if fault is not None:
        via = git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: fault)

    reading = git_probes.ref_tip(cwd, ref, via=via)

    if arrangement == "branch_present":
        assert reading.present is True
        assert reading.sha == _git(cwd, "rev-parse", "main").stdout.strip()
        assert reading.exists.yes is True
    elif arrangement in {"missing_branch", "unborn_head"}:
        assert reading.absent is True
        assert reading.sha is None
        assert reading.exists.no is True
    else:
        assert reading.inconclusive is True
        assert reading.failure is not None
        assert reading.failure.stage == "rev_parse"
        assert reading.exists.inconclusive is True
        if arrangement == "timeout":
            assert reading.failure.timed_out is True
            assert reading.failure.error_text == "command timed out after 60s"


def test_is_confirmed_missing_ref_true_for_quiet_verify_miss(tmp_path: Path) -> None:
    result = RunResult(returncode=1, stdout="", stderr="", error="command exited 1")

    reading = git_probes.ref_tip(
        tmp_path,
        "agent/x",
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: result),
    )

    assert reading.absent is True


def test_is_confirmed_missing_ref_false_for_git_error_exit_128(tmp_path: Path) -> None:
    result = RunResult(
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository (or any of the parent directories): .git",
        error="command exited 128",
    )

    reading = git_probes.ref_tip(
        tmp_path,
        "agent/x",
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: result),
    )

    assert reading.inconclusive is True
    assert reading.absent is False


def test_is_confirmed_missing_ref_false_for_timeout(tmp_path: Path) -> None:
    result = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        error="command timed out after 60s",
    )

    reading = git_probes.ref_tip(
        tmp_path,
        "agent/x",
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: result),
    )

    assert reading.inconclusive is True
    assert reading.absent is False


def test_is_confirmed_missing_ref_false_for_missing_git_binary(tmp_path: Path) -> None:
    result = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        error="[WinError 2] The system cannot find the file specified",
    )

    reading = git_probes.ref_tip(
        tmp_path,
        "agent/x",
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: result),
    )

    assert reading.inconclusive is True
    assert reading.absent is False


@pytest.mark.parametrize("ref", ["a" * 40, "bad..ref"], ids=["40_hex", "bad_ref"])
def test_ref_tip_validation(ref: str, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    reading = git_probes.ref_tip(
        repo,
        ref,
        via=git_probes.GitExec(run=_never_called),
    )

    assert reading.inconclusive is True
    assert reading.failure is not None
    assert reading.failure.stage == "validation"


def test_ref_tip_ref_with_missing_object(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    missing_sha = "1" * 40
    ref_path = repo / ".git" / "refs" / "heads" / "missing-object"
    ref_path.write_text(f"{missing_sha}\n", encoding="utf-8")

    tip = git_probes.ref_tip(repo, "missing-object")
    exists = git_probes.commit_exists(repo, missing_sha)

    assert tip.present is True
    assert tip.sha == missing_sha
    assert exists.no is True


def test_commit_exists_reading(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()

    assert git_probes.commit_exists(repo, head_sha).yes is True
    assert git_probes.commit_exists(repo, "0" * 40).no is True
    assert git_probes.commit_exists(repo, tree_sha).no is True

    empty = tmp_path / "empty"
    empty.mkdir()
    non_repository = git_probes.commit_exists(empty, head_sha)
    assert non_repository.inconclusive is True
    assert non_repository.failure is not None
    assert non_repository.failure.stage == "rev_parse"

    invalid = git_probes.commit_exists(
        repo,
        "not-a-sha",
        via=git_probes.GitExec(run=_never_called),
    )
    assert invalid.inconclusive is True
    assert invalid.failure is not None
    assert invalid.failure.stage == "validation"


def test_is_ancestor_reading(tmp_path: Path) -> None:
    repo, base, tip = _repo_with_diverged_branch(tmp_path)

    assert git_probes.is_ancestor(repo, base, tip).yes is True
    assert git_probes.is_ancestor(repo, tip, base).no is True

    unknown = git_probes.is_ancestor(repo, "0" * 40, tip)
    assert unknown.inconclusive is True
    assert unknown.failure is not None
    assert unknown.failure.stage == "merge_base"

    empty = tmp_path / "empty"
    empty.mkdir()
    non_repository = git_probes.is_ancestor(empty, base, tip)
    assert non_repository.inconclusive is True
    assert non_repository.failure is not None
    assert non_repository.failure.stage == "merge_base"

    timeout = git_probes.is_ancestor(
        repo,
        base,
        tip,
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: TIMEOUT),
    )
    assert timeout.inconclusive is True
    assert timeout.failure is not None
    assert timeout.failure.stage == "merge_base"
    assert timeout.failure.timed_out is True


def _seed_orphan_branch(repo: Path) -> str:
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input=b"""\
commit refs/heads/orphan
committer Test User <test@example.test> 0 +0000
data <<MSG
orphan history
MSG
M 100644 inline orphan.txt
data <<EOT
orphan
EOT
""",
        check=True,
        capture_output=True,
    )
    return _git(repo, "rev-parse", "refs/heads/orphan").stdout.strip()


def test_commits_ahead_reading(tmp_path: Path) -> None:
    repo, base, tip = _repo_with_diverged_branch(tmp_path)

    assert git_probes.commits_ahead(repo, base, base).zero is True
    ahead = git_probes.commits_ahead(repo, base, tip)
    assert ahead.count == 1
    assert ahead.positive is True

    orphan_tip = _seed_orphan_branch(repo)
    unrelated = git_probes.commits_ahead(repo, base, orphan_tip)
    assert unrelated.inconclusive is True
    assert unrelated.failure is not None
    assert unrelated.failure.stage == "merge_base"

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        if matches("merge_base", command):
            return RunResult(returncode=0, stdout=f"{'0' * 40}\n", stderr="")
        if matches("rev_list_count", command):
            return RunResult(returncode=0, stdout="abc\n", stderr="")
        raise AssertionError(f"unexpected argv: {command}")

    unreadable = git_probes.commits_ahead(repo, base, tip, via=git_probes.GitExec(run=fake))
    assert unreadable.inconclusive is True
    assert unreadable.failure is not None
    assert unreadable.failure.stage == "rev_list"
    assert unreadable.failure.unparsed_output == "abc\n"
    assert unreadable.failure.error_text == "non-integer output: 'abc\\n'"


def test_count_commits_reading(tmp_path: Path) -> None:
    repo, base, tip = _repo_with_diverged_branch(tmp_path)
    _git(repo, "checkout", "agent/probe")
    (repo / "second.txt").write_text("second\n", encoding="utf-8")
    _git(repo, "add", "second.txt")
    _git(repo, "commit", "-m", "second commit")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()

    count = git_probes.count_commits(repo, base, tip)
    assert count.count == 2
    assert count.positive is True

    failed = git_probes.count_commits(
        repo,
        base,
        tip,
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: EXIT_128),
    )
    assert failed.inconclusive is True
    assert failed.failure is not None
    assert failed.failure.stage == "rev_list"


def test_dirty_paths_tracked_edit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "README.md").write_text("edited\n", encoding="utf-8")

    reading = git_probes.dirty_paths(repo)

    assert reading.inconclusive is False
    assert reading.paths == ("README.md",)


def test_dirty_paths_rename_reports_the_current_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "mv", "README.md", "renamed.md")

    reading = git_probes.dirty_paths(repo)

    assert reading.inconclusive is False
    assert reading.paths == ("renamed.md",)


def test_dirty_paths_nested_untracked_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    nested = repo / "a" / "b"
    nested.mkdir(parents=True)
    (nested / "c.txt").write_text("nested\n", encoding="utf-8")

    reading = git_probes.dirty_paths(repo)

    assert reading.inconclusive is False
    assert reading.paths == ("a/b/c.txt",)


def test_dirty_paths_dot_prefixed_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    hidden = repo / ".hidden"
    hidden.write_text("original\n", encoding="utf-8")
    _git(repo, "add", ".hidden")
    _git(repo, "commit", "-m", "track hidden")
    hidden.write_text("edited\n", encoding="utf-8")

    reading = git_probes.dirty_paths(repo)

    assert reading.inconclusive is False
    assert reading.paths == (".hidden",)


def test_dirty_paths_ignore_drops_matched_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    scaffold = repo / "scaffold"
    scaffold.mkdir()
    (scaffold / "injected.txt").write_text("scaffold\n", encoding="utf-8")
    (repo / "worker.txt").write_text("worker\n", encoding="utf-8")

    reading = git_probes.dirty_paths(repo, ignore=lambda path: path.startswith("scaffold/"))

    assert reading.inconclusive is False
    assert reading.paths == ("worker.txt",)


def test_dirty_paths_runner_failure_is_inconclusive_never_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    reading = git_probes.dirty_paths(
        repo,
        via=git_probes.GitExec(run=lambda command, *, cwd, timeout_seconds: EXIT_128),
    )

    assert reading.inconclusive is True
    assert reading.paths == ()
    assert reading.failure is not None
    assert reading.failure.stage == "status"


def test_dirty_paths_argv_and_timeout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake(command: list[str], **kwargs: object) -> RunResult:
        calls.append((list(command), dict(kwargs)))
        return RunResult(returncode=0, stdout="", stderr="")

    via = git_probes.GitExec(run=fake, local_seconds=17)
    reading = git_probes.dirty_paths(repo, via=via)

    assert reading.inconclusive is False
    assert calls == [
        (
            [
                "git",
                "-c",
                "core.quotePath=off",
                "status",
                "--porcelain=v2",
                "-z",
                "--untracked-files=all",
            ],
            {"cwd": repo, "timeout_seconds": 17},
        )
    ]


def test_dirty_paths_result_refuses_bool() -> None:
    with pytest.raises(TypeError):
        bool(DirtyPaths())


def test_dirty_paths_rejects_paths_with_a_failure() -> None:
    with pytest.raises(ValueError):
        DirtyPaths(paths=("worker.txt",), failure=_failure("status"))


def test_results_refuse_bool() -> None:
    with pytest.raises(TypeError):
        bool(Answer(Tri.NO))
    with pytest.raises(TypeError):
        bool(RefTip(Tri.NO))
    with pytest.raises(TypeError):
        bool(CommitCount(0))


def test_results_reject_inconsistent_state() -> None:
    with pytest.raises(ValueError):
        Answer(Tri.YES, failure=_failure())
    with pytest.raises(ValueError):
        Answer(Tri.INCONCLUSIVE)
    with pytest.raises(ValueError):
        RefTip(Tri.YES)
    with pytest.raises(ValueError):
        CommitCount(None)

    answer = Answer(Tri.NO)
    with pytest.raises(dataclasses.FrozenInstanceError):
        answer.state = Tri.YES


def test_runner_sees_only_cwd_and_timeout(tmp_path: Path) -> None:
    repo, base, tip = _repo_with_diverged_branch(tmp_path)
    calls: list[tuple[list[str], Path, int]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((list(command), cwd, timeout_seconds))
        return EXIT_128

    via = git_probes.GitExec(run=fake, local_seconds=7)
    git_probes.ref_tip(repo, "main", via=via)
    git_probes.commit_exists(repo, base, via=via)
    git_probes.is_ancestor(repo, base, tip, via=via)
    git_probes.commits_ahead(repo, base, tip, via=via)
    git_probes.count_commits(repo, base, tip, via=via)

    assert len(calls) == 5
    assert all(cwd == repo for _command, cwd, _timeout in calls)
    assert all(timeout_seconds == 7 for _command, _cwd, timeout_seconds in calls)


def test_run_none_resolves_subprocess_runner_per_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    calls: list[list[str]] = []

    def fake(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return RunResult(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess_runner, "run_captured", fake)

    reading = git_probes.commit_exists(repo, head_sha, via=git_probes.GitExec())

    assert reading.no is True
    assert len(calls) == 1


def test_probe_argv_matches_fault_table(tmp_path: Path) -> None:
    repo, base, tip = _repo_with_diverged_branch(tmp_path)
    calls: list[list[str]] = []

    def recording(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(list(command))
        return run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)

    via = git_probes.GitExec(run=recording)
    assert git_probes.ref_tip(repo, "main", via=via).present is True
    assert git_probes.commit_exists(repo, base, via=via).yes is True
    assert git_probes.is_ancestor(repo, base, tip, via=via).yes is True
    assert git_probes.commits_ahead(repo, base, tip, via=via).count == 1
    assert git_probes.count_commits(repo, base, tip, via=via).count == 1

    assert matches("rev_parse_verify", calls[0])
    assert matches("rev_parse_verify", calls[1])
    assert matches("is_ancestor", calls[2])
    assert matches("merge_base", calls[3])
    assert matches("rev_list_count", calls[4])
    assert matches("rev_list_count", calls[5])
