"""The watcher against a real local origin, with the cloud session played by a second clone."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from charlie_work.cloud_session import aux_branch, bootstrap, state, watch
from charlie_work.cloud_session.driver import CloudStart
from charlie_work.verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME

BRANCH = "agent/issue-7-fix-thing"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


class FakeDriver:
    name = "fake"

    def __init__(self, start: CloudStart | None = None) -> None:
        self._start = start or CloudStart(ok=True, session_id="session_new", url="https://x/new")
        self.started: list[tuple[str, Path, str]] = []
        self.sent: list[tuple[str, str]] = []

    def start(self, description: str, *, cwd: Path, session_name: str, env: object) -> CloudStart:
        self.started.append((description, cwd, session_name))
        return self._start

    def send(self, session_id: str, text: str, *, cwd: Path, env: object) -> bool:
        self.sent.append((session_id, text))
        return True


class Rig:
    """An origin, the fleet's worktree on the dispatched branch, and the session's own clone."""

    def __init__(self, root: Path) -> None:
        origin = root / "origin.git"
        _git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(origin))
        self.worktree = root / "worktree"
        _git(root, "clone", "--quiet", str(origin), str(self.worktree))
        (self.worktree / "README.md").write_text("seed\n", encoding="utf-8")
        _git(self.worktree, "add", "README.md")
        _git(self.worktree, "commit", "--quiet", "-m", "seed")
        _git(self.worktree, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        _git(self.worktree, "checkout", "--quiet", "-b", BRANCH)
        self.vm = root / "vm"
        self.sessions = root / "sessions"
        self.log: list[str] = []
        self.clock = 0.0
        self._origin = origin

    def cfg(self, **overrides: object) -> watch.WatchConfig:
        values: dict = {
            "issue_number": 7,
            "branch": BRANCH,
            "worktree": self.worktree,
            "sessions_dir": self.sessions,
            "prompt_text": "Fix the thing.\n",
            "poll_seconds": 60.0,
            "max_session_minutes": 10.0,
        }
        return watch.WatchConfig(**{**values, **overrides})

    def run(
        self, driver: FakeDriver, on_sleep: Callable[[], None] | None = None, **overrides: object
    ) -> int:
        def sleep(seconds: float) -> None:
            self.clock += seconds
            if on_sleep is not None:
                on_sleep()

        return watch.run(
            self.cfg(**overrides),
            driver,
            env={},
            sleep=sleep,
            monotonic=lambda: self.clock,
            log=self.log.append,
        )

    def session_commits(self) -> str:
        """The session clones the dispatched branch, commits, and pushes it; returns the head."""
        if not self.vm.exists():
            _git(self.vm.parent, "clone", "--quiet", "--branch", BRANCH, str(self._origin), "vm")
        (self.vm / "fix.txt").write_text("fixed\n", encoding="utf-8")
        _git(self.vm, "add", "fix.txt")
        _git(self.vm, "commit", "--quiet", "-m", "fix: the thing")
        _git(self.vm, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
        return _git(self.vm, "rev-parse", "HEAD")

    def session_reports(self, outcome: dict, attempt: int = 1) -> None:
        """The session pushes its outcome branch, once however often it is asked."""
        if f"fleet-outcome/issue-7-a{attempt}" in self.remote_branches():
            return
        aux_branch.push_file_branch(
            self.vm if self.vm.exists() else self.worktree,
            f"fleet-outcome/issue-7-a{attempt}",
            "worker-outcome.json",
            json.dumps(outcome),
        )

    def remote_branches(self) -> set[str]:
        lines = _git(self.worktree, "ls-remote", "--heads", "origin").splitlines()
        return {line.split("\t")[1].removeprefix("refs/heads/") for line in lines}

    def local_outcome(self) -> dict | None:
        path = self.worktree / ".worker-outcome.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_completed_session_lands_in_the_worktree(rig: Rig) -> None:
    driver = FakeDriver()
    seen: dict[str, str] = {}

    def session() -> None:
        if seen:
            return
        seen["prompt"] = (
            aux_branch.read_file_branch(
                rig.worktree, "fleet-prompt/issue-7-a1", "worker-prompt.md"
            )
            or ""
        )
        seen["head"] = rig.session_commits()
        rig.session_reports(
            {
                "push_succeeded": True,
                "head_sha": seen["head"],
                "pr_title": "fix: the thing",
                "pr_body": "Fixes #7",
                "tests": {"command": "pytest", "passed": 3, "failed": 0},
            }
        )

    assert rig.run(driver, session) == watch.EXIT_OK

    description, cwd, name = driver.started[0]
    assert "fleet-prompt/issue-7-a1" in description and "\n" not in description
    assert (cwd, name) == (rig.worktree, "fleet-issue-7-a1")
    assert "fleet-outcome/issue-7-a1" in seen["prompt"]
    assert seen["prompt"].endswith("Fix the thing.")
    assert "`/tmp` is private" in seen["prompt"]
    assert "that tool is not installed here" in seen["prompt"]
    assert "Post no comment on" in seen["prompt"]
    assert _git(rig.worktree, "rev-parse", "HEAD") == seen["head"]
    assert rig.local_outcome() == {
        "push_succeeded": True,
        "head_sha": seen["head"],
        "pr_title": "fix: the thing",
        "pr_body": "Fixes #7",
        "tests": {"command": "pytest", "passed": 3, "failed": 0},
        "pr_created": False,
    }
    assert rig.remote_branches() == {"main", BRANCH}
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and saved.finished and saved.session_id == "session_new"
    assert driver.sent == []


def test_blocked_session_writes_the_blocked_outcome(rig: Rig) -> None:
    blocked = {"outcome": "blocked", "reason_kind": "needs_host", "detail": "needs the host"}
    assert rig.run(FakeDriver(), lambda: rig.session_reports(blocked)) == watch.EXIT_OK
    assert rig.local_outcome() == blocked


def test_verified_no_changes_session_is_carried_verbatim_without_moving_the_branch(
    rig: Rig,
) -> None:
    claim = {"outcome": VERIFIED_NO_CHANGES_OUTCOME, "detail": "pytest -q: 3 passed", "extra": 1}
    before = _git(rig.worktree, "rev-parse", "HEAD")
    driver = FakeDriver()

    assert rig.run(driver, lambda: rig.session_reports(claim)) == watch.EXIT_OK

    assert rig.local_outcome() == claim
    assert _git(rig.worktree, "rev-parse", "HEAD") == before
    assert rig.remote_branches() == {"main", BRANCH}
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and saved.finished
    assert driver.sent == []


def test_verified_no_changes_claim_over_a_pushed_branch_mirrors_the_branch(rig: Rig) -> None:
    claim = {"outcome": VERIFIED_NO_CHANGES_OUTCOME, "detail": "nothing to change"}
    pushed: list[str] = []

    def session() -> None:
        if not pushed:
            pushed.append(rig.session_commits())
        rig.session_reports(claim)

    assert rig.run(FakeDriver(), session) == watch.EXIT_OK

    assert _git(rig.worktree, "rev-parse", "HEAD") == pushed[0]
    assert rig.local_outcome() == claim
    assert rig.remote_branches() == {"main", BRANCH}


def test_verified_no_changes_claim_that_cannot_be_mirrored_fails_like_a_push(rig: Rig) -> None:
    claim = {"outcome": VERIFIED_NO_CHANGES_OUTCOME, "detail": "nothing to change"}
    done: list[bool] = []

    def session() -> None:
        if not done:
            _git(rig.worktree, "commit", "--quiet", "--allow-empty", "-m", "local divergence")
            rig.session_commits()
            done.append(True)
        rig.session_reports(claim)

    assert rig.run(FakeDriver(), session) == watch.EXIT_BRANCH

    assert any(line.startswith(watch.MARK_OUTCOME_INVALID) for line in rig.log)
    assert rig.local_outcome() is None
    assert rig.remote_branches() == {"main", BRANCH}


def test_failed_start_reports_unavailable_and_cleans_up(rig: Rig) -> None:
    driver = FakeDriver(CloudStart(ok=False, output="usage limit reached", returncode=1))

    assert rig.run(driver) == watch.EXIT_START_FAILED

    assert rig.log[0].startswith(watch.MARK_UNAVAILABLE)
    assert "usage limit reached" in rig.log
    assert rig.local_outcome() is None
    assert rig.remote_branches() == {"main", BRANCH}
    assert state.load(state.state_path(rig.sessions, 7)) is None


def test_unusable_outcome_is_rejected(rig: Rig) -> None:
    code = rig.run(FakeDriver(), lambda: rig.session_reports({"push_succeeded": True}))
    assert code == watch.EXIT_OUTCOME_INVALID
    assert any(line.startswith(watch.MARK_OUTCOME_INVALID) for line in rig.log)
    assert rig.local_outcome() is None


def test_outcome_naming_a_head_the_branch_never_reaches_is_rejected(rig: Rig) -> None:
    claim = {
        "push_succeeded": True,
        "head_sha": "b" * 40,
        "pr_title": "fix: x",
        "pr_body": "Fixes #7",
    }
    code = rig.run(FakeDriver(), lambda: rig.session_reports(claim))
    assert code == watch.EXIT_OUTCOME_INVALID
    assert rig.local_outcome() is None


def test_silent_session_times_out_and_is_told_to_stop(rig: Rig) -> None:
    driver = FakeDriver()

    assert rig.run(driver, max_session_minutes=3.0) == watch.EXIT_TIMEOUT

    assert driver.sent == [("session_new", bootstrap.STOP_TEXT)]
    assert any(line.startswith(watch.MARK_TIMEOUT) for line in rig.log)
    assert rig.remote_branches() == {"main", BRANCH}
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and saved.finished


def test_relaunch_stops_the_earlier_session_and_uses_a_new_attempt(rig: Rig) -> None:
    state.save(
        state.state_path(rig.sessions, 7),
        state.CloudSessionState(
            attempt=1,
            session_id="session_old",
            url="https://x/old",
            prompt_branch="fleet-prompt/issue-7-a1",
            outcome_branch="fleet-outcome/issue-7-a1",
            started_at="2026-12-11T00:00:00+00:00",
        ),
    )
    driver = FakeDriver()
    blocked = {"outcome": "blocked", "reason_kind": "needs_host", "detail": "d"}

    code = rig.run(driver, lambda: rig.session_reports(blocked, attempt=2))

    assert code == watch.EXIT_OK
    assert driver.sent == [("session_old", bootstrap.STOP_TEXT)]
    assert driver.started[0][2] == "fleet-issue-7-a2"
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and saved.attempt == 2 and saved.session_id == "session_new"


def test_release_session_stops_an_unfinished_session_once(rig: Rig) -> None:
    driver = FakeDriver()
    assert rig.run(driver, max_session_minutes=0.0) == watch.EXIT_TIMEOUT
    path = state.state_path(rig.sessions, 7)
    recorded = state.load(path)
    assert recorded is not None
    state.save(path, state.CloudSessionState(**{**recorded.__dict__, "finished": False}))
    driver.sent.clear()

    first = watch.release_session(
        rig.sessions, 7, rig.worktree, driver, env={}, log=rig.log.append
    )
    second = watch.release_session(
        rig.sessions, 7, rig.worktree, driver, env={}, log=rig.log.append
    )

    assert first is not None and first.finished and second == first
    assert driver.sent == [("session_new", bootstrap.STOP_TEXT)]


def test_release_session_without_a_record_is_a_no_op(rig: Rig) -> None:
    driver = FakeDriver()
    assert watch.release_session(rig.sessions, 7, rig.worktree, driver, env={}) is None
    assert driver.sent == []
