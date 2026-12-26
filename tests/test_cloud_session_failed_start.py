"""A start that fails takes back the work branch the watcher published, and only that one."""

from __future__ import annotations

from pathlib import Path

import pytest
from _cloud_watch_rig import BRANCH, FakeDriver, Rig, git

from charlie_work.cloud_session import aux_branch, watch
from charlie_work.cloud_session.driver import CloudStart

FAILED = CloudStart(ok=False, output="usage limit reached", returncode=1)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


class MovesTheBranchThenFails(FakeDriver):
    """The fire is refused, but not before something else pushed to the work branch."""

    def __init__(self, rig: Rig) -> None:
        super().__init__(FAILED)
        self._rig = rig

    def start(self, description: str, *, cwd: Path, session_name: str, env: object) -> CloudStart:
        self._rig.session_commits()
        return super().start(description, cwd=cwd, session_name=session_name, env=env)


def test_a_failed_start_removes_the_work_branch_it_pushed(rig: Rig) -> None:
    assert rig.run(FakeDriver(FAILED)) == watch.EXIT_START_FAILED

    assert rig.remote_branches() == {"main"}
    assert rig.log[-1].startswith(watch.MARK_UNAVAILABLE)


def test_a_failed_start_leaves_a_work_branch_that_moved(rig: Rig) -> None:
    assert rig.run(MovesTheBranchThenFails(rig)) == watch.EXIT_START_FAILED

    assert rig.remote_branches() == {"main", BRANCH}
    assert rig.log[-1].startswith(watch.MARK_UNAVAILABLE)


def test_a_failed_start_leaves_a_work_branch_that_was_there_before(rig: Rig) -> None:
    git(rig.worktree, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
    before = aux_branch.remote_heads(rig.worktree, [BRANCH])

    assert rig.run(FakeDriver(FAILED)) == watch.EXIT_START_FAILED

    assert aux_branch.remote_heads(rig.worktree, [BRANCH]) == before
    assert rig.remote_branches() == {"main", BRANCH}


def test_a_work_branch_that_cannot_be_checked_is_left_and_the_marker_stays_last(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_heads = aux_branch.remote_heads
    calls: list[int] = []

    def heads(repo: Path, branches: list[str], **kw: object) -> dict[str, str]:
        calls.append(1)
        if len(calls) > 2:
            raise aux_branch.AuxBranchError("origin went away")
        return real_heads(repo, branches, **kw)

    monkeypatch.setattr(watch.aux_branch, "remote_heads", heads)

    assert rig.run(FakeDriver(FAILED)) == watch.EXIT_START_FAILED

    assert rig.remote_branches() == {"main", BRANCH}
    assert any("origin went away" in line for line in rig.log)
    assert rig.log[-1].startswith(watch.MARK_UNAVAILABLE)
