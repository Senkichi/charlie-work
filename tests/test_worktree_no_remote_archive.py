from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

import charlie_work.subprocess_runner as subprocess_runner
from _worktree_fixtures import (
    REJECTED_PUSH_MESSAGE,
    _clone_repo,
    _git,
    _init_repo,
    _reject_pushes,
    _seed_diverged_branch,
)
from _worktree_fixtures import _wt_scratch as _register_wt_scratch  # noqa: F401 -- registers the wt_scratch fixture: worker sandboxes redirect TEMP/TMPDIR deep inside the checkout, where tmp_path-derived repo roots overrun git's internal worktree-path buffer (``git worktree add`` exits 128)
from charlie_work import worktree_archive
from charlie_work.config import DispatchConfig, OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeUnsafeError, create_worktree, remove_worktree


def _commit_in(worktree_path: Path, name: str = "work.txt") -> str:
    (worktree_path / name).write_text("local work\n", encoding="utf-8")
    _git(worktree_path, "add", name)
    _git(worktree_path, "commit", "-m", "worker commit on agent branch")
    return _git(worktree_path, "rev-parse", "HEAD").stdout.strip()


def _archive_refs(repo_root: Path, branch: str) -> dict[str, str]:
    out = _git(
        repo_root,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        "refs/heads/archive/",
    ).stdout
    prefix = f"archive/{branch}-"
    refs: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        refname, sha = line.split(" ", 1)
        name = refname[len("refs/heads/") :]
        if name.startswith(prefix):
            refs[name] = sha
    return refs


def _today() -> str:
    return datetime.now(UTC).strftime("%Y%m%d")


def test_no_remote_diverged_branch_is_archived_and_recreated(wt_scratch: Path) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-144-example"
    main_tip = _git(repo_root, "rev-parse", "main").stdout.strip()

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=144)
    old_tip = _commit_in(info1.path)
    assert old_tip != main_tip
    assert remove_worktree(repo_root, info1.path)
    assert not info1.path.exists()

    info2 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=144)

    archives = _archive_refs(repo_root, branch)
    assert archives == {f"archive/{branch}-{_today()}": old_tip}
    assert _git(repo_root, "rev-parse", branch).stdout.strip() == main_tip
    assert info2.path.exists()
    assert not (info2.path / "work.txt").exists()


def test_no_remote_diverged_worktree_present_is_archived_and_pruned(
    wt_scratch: Path,
) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-200-live-worktree"
    main_tip = _git(repo_root, "rev-parse", "main").stdout.strip()

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=200)
    old_tip = _commit_in(info1.path)

    info2 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=200)

    assert info2.reclaimed == "pruned"
    archives = _archive_refs(repo_root, branch)
    assert archives == {f"archive/{branch}-{_today()}": old_tip}
    assert _git(repo_root, "rev-parse", branch).stdout.strip() == main_tip
    assert info2.path.exists()


def test_no_remote_existing_identical_archive_ref_is_reused(wt_scratch: Path) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-201-idempotent"
    main_tip = _git(repo_root, "rev-parse", "main").stdout.strip()

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=201)
    old_tip = _commit_in(info1.path)
    assert remove_worktree(repo_root, info1.path)

    _git(repo_root, "branch", f"archive/{branch}-{_today()}", old_tip)

    info2 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=201)

    assert _archive_refs(repo_root, branch) == {f"archive/{branch}-{_today()}": old_tip}
    assert _git(repo_root, "rev-parse", branch).stdout.strip() == main_tip
    assert info2.path.exists()


def test_no_remote_archive_name_collision_gets_suffix(wt_scratch: Path) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-202-collision"
    main_tip = _git(repo_root, "rev-parse", "main").stdout.strip()

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=202)
    old_tip = _commit_in(info1.path)
    assert remove_worktree(repo_root, info1.path)

    _git(repo_root, "branch", f"archive/{branch}-{_today()}", main_tip)

    create_worktree(repo_root, branch, base_ref="HEAD", issue_number=202)

    archives = _archive_refs(repo_root, branch)
    assert archives == {
        f"archive/{branch}-{_today()}": main_tip,
        f"archive/{branch}-{_today()}-2": old_tip,
    }


def test_no_remote_archive_failure_falls_through_to_refusal(wt_scratch: Path) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-206-archive-failure"

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=206)
    old_tip = _commit_in(info1.path)
    assert remove_worktree(repo_root, info1.path)
    assert not info1.path.exists()

    _git(repo_root, "branch", "archive")

    with pytest.raises(WorktreeUnsafeError, match="local commit"):
        create_worktree(repo_root, branch, base_ref="HEAD", issue_number=206)

    assert _git(repo_root, "rev-parse", branch).stdout.strip() == old_tip
    assert _archive_refs(repo_root, branch) == {}
    assert not info1.path.exists()


def test_no_remote_archive_kill_switch_off_still_refuses(wt_scratch: Path) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-203-kill-switch"

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=203)
    _commit_in(info1.path)
    assert remove_worktree(repo_root, info1.path)

    config = OrchestratorConfig(dispatch=DispatchConfig(archive_unreachable_local_commits=False))
    with pytest.raises(WorktreeUnsafeError, match="local commit"):
        create_worktree(repo_root, branch, base_ref="HEAD", issue_number=203, config=config)

    assert _archive_refs(repo_root, branch) == {}
    assert (
        _git(repo_root, "rev-parse", branch).stdout.strip()
        != _git(repo_root, "rev-parse", "main").stdout.strip()
    )


def test_with_remote_unpushed_commits_still_refuses(wt_scratch: Path) -> None:
    remote_repo = wt_scratch / "remote"
    _init_repo(remote_repo)
    repo_root = wt_scratch / "repo"
    _clone_repo(remote_repo, repo_root)
    _reject_pushes(remote_repo)
    branch = "agent/issue-204-remote"
    main_tip = _git(repo_root, "rev-parse", "main").stdout.strip()

    old_tip = _seed_diverged_branch(repo_root, branch)

    with pytest.raises(WorktreeUnsafeError, match="local commit") as excinfo:
        create_worktree(repo_root, branch, base_ref="HEAD", issue_number=204)
    assert REJECTED_PUSH_MESSAGE in str(excinfo.value)

    assert _archive_refs(repo_root, branch) == {}
    assert _git(repo_root, "rev-parse", branch).stdout.strip() == old_tip
    assert old_tip != main_tip


def test_no_remote_archive_emits_event(wt_scratch: Path) -> None:
    repo_root = wt_scratch / "repo"
    _init_repo(repo_root)
    branch = "agent/issue-205-event"

    info1 = create_worktree(repo_root, branch, base_ref="HEAD", issue_number=205)
    old_tip = _commit_in(info1.path)
    assert remove_worktree(repo_root, info1.path)

    config = OrchestratorConfig()
    create_worktree(repo_root, branch, base_ref="HEAD", issue_number=205, config=config)

    state_file = repo_root / ".var" / "charlie-work" / "state.json"
    events = query_events(state_file, kind="worktree_local_commits_archived")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["branch"] == branch
    assert payload["archive_ref"] == f"archive/{branch}-{_today()}"
    assert payload["tip_sha"] == old_tip
    assert payload["issue_number"] == 205


def test_archive_name_probe_reads_through_the_default_git_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    branch = "agent/archive-probe"
    tip_sha = _seed_diverged_branch(repo_root, branch)
    delegate = subprocess_runner.run_captured
    calls: list[tuple[list[str], Path, int]] = []

    def recorder(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append((list(command), cwd, timeout_seconds))
        return delegate(command, cwd=cwd, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(subprocess_runner, "run_captured", recorder)

    expected_name = f"archive/{branch}-{_today()}"

    assert (
        worktree_archive._archive_unreachable_branch_tip(repo_root, branch, tip_sha)
        == expected_name
    )
    assert (
        ["git", "rev-parse", "--verify", "-q", f"refs/heads/{expected_name}"],
        repo_root,
        60,
    ) in calls


def test_archive_refuses_when_the_name_probe_is_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    branch = "agent/archive-inconclusive"
    tip_sha = _seed_diverged_branch(repo_root, branch)
    delegate = subprocess_runner.run_captured
    expected_name = f"archive/{branch}-{_today()}"
    probe_argv = ["git", "rev-parse", "--verify", "-q", f"refs/heads/{expected_name}"]
    calls: list[list[str]] = []

    def recorder(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        argv = list(command)
        calls.append(argv)
        if argv == probe_argv:
            return RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: bad",
                error="command exited 128",
            )
        return delegate(command, cwd=cwd, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(subprocess_runner, "run_captured", recorder)

    assert worktree_archive._archive_unreachable_branch_tip(repo_root, branch, tip_sha) is None
    assert probe_argv in calls
    assert (
        _git(repo_root, "for-each-ref", "--format=%(refname)", "refs/heads/archive/").stdout == ""
    )
