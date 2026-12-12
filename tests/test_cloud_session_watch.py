"""The watcher against a real local origin, with the cloud session played by a second clone."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from charlie_work.cloud_session import aux_branch, bootstrap, state, watch
from charlie_work.cloud_session.driver import CloudStart
from charlie_work.state import StateLockBusy
from charlie_work.verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME

BRANCH = "agent/issue-7-fix-thing"
BLOCKED = {"outcome": "blocked", "reason_kind": "needs_host", "detail": "needs the host"}
NO_PUSH_CLAIMS = [
    pytest.param(BLOCKED, id="blocked"),
    pytest.param({"outcome": VERIFIED_NO_CHANGES_OUTCOME, "detail": "all passed"}, id="verified"),
]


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

    def __init__(self, start: CloudStart | None = None, *, delivers: bool = True) -> None:
        self._start = start or CloudStart(ok=True, session_id="session_new", url="https://x/new")
        self._delivers = delivers
        self.started: list[tuple[str, Path, str]] = []
        self.sent: list[tuple[str, str]] = []

    def start(self, description: str, *, cwd: Path, session_name: str, env: object) -> CloudStart:
        self.started.append((description, cwd, session_name))
        return self._start

    def send(self, session_id: str, text: str, *, cwd: Path, env: object) -> bool:
        self.sent.append((session_id, text))
        return self._delivers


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
    assert "Every outcome shape is delivered this way" in seen["prompt"]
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
    assert rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED)) == watch.EXIT_OK
    assert rig.local_outcome() == BLOCKED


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


@pytest.mark.parametrize("claim", NO_PUSH_CLAIMS)
def test_no_push_outcome_over_a_pushed_branch_mirrors_the_branch(
    rig: Rig, claim: dict[str, str]
) -> None:
    pushed: list[str] = []

    def session() -> None:
        if not pushed:
            pushed.append(rig.session_commits())
        rig.session_reports(claim)

    assert rig.run(FakeDriver(), session) == watch.EXIT_OK

    assert _git(rig.worktree, "rev-parse", "HEAD") == pushed[0]
    assert rig.local_outcome() == claim
    assert rig.remote_branches() == {"main", BRANCH}


@pytest.mark.parametrize("claim", NO_PUSH_CLAIMS)
def test_no_push_outcome_that_cannot_be_mirrored_fails_like_a_push(
    rig: Rig, claim: dict[str, str]
) -> None:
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

    assert rig.log == [
        "usage limit reached",
        f"{watch.MARK_UNAVAILABLE}: no cloud session was created (exit 1)",
    ]
    assert rig.local_outcome() is None
    assert rig.remote_branches() == {"main", BRANCH}
    assert state.load(state.state_path(rig.sessions, 7)) is None


def test_a_long_echo_is_cut_to_its_end_and_the_marker_stays_last(rig: Rig) -> None:
    echo = (
        "".join(f"line {n:04d} of the cloud CLI output\n" for n in range(300)) + "usage limit hit"
    )
    assert len(echo) > 10_000
    driver = FakeDriver(CloudStart(ok=False, output=echo, returncode=1))

    assert rig.run(driver) == watch.EXIT_START_FAILED

    non_empty = [line for line in rig.log if line.strip()]
    assert non_empty[-1].startswith(f"{watch.MARK_UNAVAILABLE}:")
    [echoed] = [line for line in rig.log if "usage limit hit" in line]
    assert len(echoed) <= watch.ECHO_TAIL_CHARS
    assert echoed == echo[-watch.ECHO_TAIL_CHARS :]


def test_the_marker_stays_last_when_the_cleanup_after_a_failed_start_fails(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_delete = aux_branch.delete_branch
    calls: list[str] = []

    def delete(repo: Path, branch: str, **_kw: object) -> bool:
        calls.append(branch)
        return real_delete(repo, branch) if len(calls) == 1 else False

    monkeypatch.setattr(watch.aux_branch, "delete_branch", delete)
    driver = FakeDriver(CloudStart(ok=False, output="usage limit reached", returncode=1))

    assert rig.run(driver) == watch.EXIT_START_FAILED

    assert "could not delete branch" in rig.log[0]
    assert rig.log[-1].startswith(f"{watch.MARK_UNAVAILABLE}:")


def test_an_exception_text_logged_with_the_marker_comes_first_and_is_cut(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    detail = "x" * 5000 + "remote: the push was refused"

    def refuse(*args: object, **kwargs: object) -> str:
        raise aux_branch.AuxBranchError(detail)

    monkeypatch.setattr(watch.aux_branch, "push_file_branch", refuse)

    assert rig.run(FakeDriver()) == watch.EXIT_BRANCH

    assert rig.log[-1] == f"{watch.MARK_UNAVAILABLE}: could not publish the prompt branch"
    assert rig.log[-2] == detail[-watch.ECHO_TAIL_CHARS :]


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


class RaisingStartDriver(FakeDriver):
    def start(self, description: str, *, cwd: Path, session_name: str, env: object) -> CloudStart:
        raise RuntimeError("incomplete read")


@pytest.mark.parametrize("delivers", [True, False])
@pytest.mark.parametrize("error", [OSError("disk full"), StateLockBusy("held elsewhere")])
def test_session_that_cannot_be_recorded_is_stopped_and_released(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, delivers: bool, error: Exception
) -> None:
    def unwritable(path: Path, record: state.CloudSessionState) -> None:
        raise error

    monkeypatch.setattr(watch.state, "save", unwritable)
    driver = FakeDriver(delivers=delivers)

    assert rig.run(driver) == watch.EXIT_WATCHER_ERROR

    assert driver.sent == [("session_new", bootstrap.STOP_TEXT)]
    assert any(
        line.startswith(watch.MARK_WATCHER_ERROR) and f"stop delivered={delivers}" in line
        for line in rig.log
    )
    assert rig.remote_branches() == {"main", BRANCH}
    assert rig.local_outcome() is None


@pytest.mark.parametrize("error", [OSError("disk full"), StateLockBusy("held elsewhere")])
def test_finished_record_that_cannot_be_written_leaves_the_outcome_standing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def save_finished(path: Path, record: state.CloudSessionState) -> None:
        raise error

    monkeypatch.setattr(watch.state, "save_finished", save_finished)

    assert rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED)) == watch.EXIT_OK

    assert rig.local_outcome() == BLOCKED
    assert rig.remote_branches() == {"main", BRANCH}
    assert any(line.startswith(watch.MARK_WATCHER_ERROR) for line in rig.log)
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and not saved.finished


def test_local_outcome_that_cannot_be_written_is_a_watcher_error(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unwritable(path: Path, value: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(watch, "write_json_atomic", unwritable)

    assert rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED)) == watch.EXIT_WATCHER_ERROR

    assert rig.local_outcome() is None
    assert any(line.startswith(watch.MARK_WATCHER_ERROR) for line in rig.log)
    assert rig.remote_branches() == {"main", BRANCH}
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and saved.finished


def test_start_that_raises_is_a_failed_start(rig: Rig) -> None:
    assert rig.run(RaisingStartDriver()) == watch.EXIT_START_FAILED

    assert rig.log[0] == "RuntimeError: incomplete read"
    assert rig.log[-1].startswith(watch.MARK_UNAVAILABLE)
    assert rig.remote_branches() == {"main", BRANCH}
    assert state.load(state.state_path(rig.sessions, 7)) is None


def _diverge_origin_branch(rig: Rig) -> None:
    """Another clone pushes work to the dispatched branch, so the worktree's push is not a fast-forward."""
    root = rig.worktree.parent
    other = root / "other"
    _git(root, "clone", "--quiet", str(root / "origin.git"), "other")
    (other / "partial.txt").write_text("partial\n", encoding="utf-8")
    _git(other, "add", "partial.txt")
    _git(other, "commit", "--quiet", "-m", "partial work")
    _git(other, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")


def _lose_origin(rig: Rig) -> None:
    _git(rig.worktree, "remote", "set-url", "origin", str(rig.worktree.parent / "no-such.git"))


def test_rejected_branch_push_is_a_branch_failure_not_unavailable(rig: Rig) -> None:
    _diverge_origin_branch(rig)
    driver = FakeDriver()

    assert rig.run(driver) == watch.EXIT_BRANCH

    assert rig.log[0].startswith(watch.MARK_BRANCH_REJECTED)
    assert not any(watch.MARK_UNAVAILABLE in line for line in rig.log)
    assert driver.started == []
    assert state.load(state.state_path(rig.sessions, 7)) is None


def test_a_push_the_remote_refuses_is_marked_rejected(rig: Rig) -> None:
    _diverge_origin_branch(rig)

    with pytest.raises(aux_branch.AuxBranchError) as raised:
        aux_branch.push_head(rig.worktree, BRANCH)

    assert raised.value.rejected is True


def test_a_push_that_cannot_reach_the_remote_is_not_marked_rejected(rig: Rig) -> None:
    _lose_origin(rig)

    with pytest.raises(aux_branch.AuxBranchError) as raised:
        aux_branch.push_head(rig.worktree, BRANCH)

    assert raised.value.rejected is False


def test_an_unreachable_origin_at_publish_is_unavailable_not_a_branch_rejection(rig: Rig) -> None:
    _lose_origin(rig)
    driver = FakeDriver()

    assert rig.run(driver) == watch.EXIT_BRANCH

    assert rig.log[-1].startswith(f"{watch.MARK_UNAVAILABLE}:")
    assert not any(line.startswith(watch.MARK_BRANCH_REJECTED) for line in rig.log)
    assert driver.started == []
    assert state.load(state.state_path(rig.sessions, 7)) is None


def test_outcome_branch_that_reads_badly_once_still_completes(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_read = aux_branch.read_file_branch
    reads: list[str] = []

    def flaky(repo: Path, branch: str, filename: str, **_kw: object) -> str | None:
        reads.append(branch)
        return None if len(reads) == 1 else real_read(repo, branch, filename)

    monkeypatch.setattr(watch.aux_branch, "read_file_branch", flaky)

    assert rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED)) == watch.EXIT_OK

    assert len(reads) == 2
    assert rig.local_outcome() == BLOCKED


def test_outcome_branch_that_never_reads_is_rejected_after_the_settle_polls(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    def unreadable(repo: Path, branch: str, filename: str, **_kw: object) -> None:
        reads.append(branch)

    monkeypatch.setattr(watch.aux_branch, "read_file_branch", unreadable)

    code = rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED))

    assert code == watch.EXIT_OUTCOME_INVALID
    assert len(reads) == watch.HEAD_SETTLE_POLLS + 1
    assert any(line.startswith(watch.MARK_OUTCOME_INVALID) for line in rig.log)
    assert rig.local_outcome() is None


def test_timeout_with_an_undelivered_stop_leaves_the_session_unfinished(rig: Rig) -> None:
    assert rig.run(FakeDriver(delivers=False), max_session_minutes=3.0) == watch.EXIT_TIMEOUT

    assert any("stop delivered=False" in line for line in rig.log)
    assert rig.remote_branches() == {"main", BRANCH}
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and not saved.finished


def test_release_session_retries_a_stop_that_was_not_delivered(rig: Rig) -> None:
    path = state.state_path(rig.sessions, 7)
    state.save(
        path,
        state.CloudSessionState(
            attempt=1,
            session_id="session_old",
            url="https://x/old",
            prompt_branch="fleet-prompt/issue-7-a1",
            outcome_branch="fleet-outcome/issue-7-a1",
            started_at="2026-12-11T00:00:00+00:00",
        ),
    )
    lost = FakeDriver(delivers=False)
    first = watch.release_session(rig.sessions, 7, rig.worktree, lost, env={}, log=rig.log.append)
    assert first is not None and not first.finished
    saved = state.load(path)
    assert saved is not None and not saved.finished

    delivered = FakeDriver()
    second = watch.release_session(
        rig.sessions, 7, rig.worktree, delivered, env={}, log=rig.log.append
    )

    assert second is not None and second.finished
    assert delivered.sent == [("session_old", bootstrap.STOP_TEXT)]
    saved = state.load(path)
    assert saved is not None and saved.finished


def test_a_branch_that_cannot_be_deleted_is_logged(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_delete = aux_branch.delete_branch
    calls: list[str] = []

    def delete(repo: Path, branch: str, **_kw: object) -> bool:
        calls.append(branch)
        return real_delete(repo, branch) if len(calls) == 1 else False

    monkeypatch.setattr(watch.aux_branch, "delete_branch", delete)

    assert rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED)) == watch.EXIT_OK

    lines = [line for line in rig.log if "could not delete branch" in line]
    assert [line.split()[-3] for line in lines] == [
        "fleet-prompt/issue-7-a1",
        "fleet-outcome/issue-7-a1",
    ]


def _main_argv(root: Path, prompt: Path) -> list[str]:
    return [
        "--issue", "7",
        "--branch", BRANCH,
        "--prompt-path", str(prompt),
        "--sessions-dir", str(root / "sessions"),
        "--trigger-id", "trigger-placeholder",
        "--fire-token-env", "TOKEN_ENV_PLACEHOLDER",
    ]  # fmt: skip


def test_main_reports_an_unreadable_prompt_as_a_watcher_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    code = watch.main(_main_argv(tmp_path, tmp_path / "missing.md"))

    assert code == watch.EXIT_WATCHER_ERROR
    assert watch.MARK_WATCHER_ERROR in capsys.readouterr().out


def test_main_turns_an_unexpected_error_into_a_watcher_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Fix it.\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def boom(*args: object, **kwargs: object) -> int:
        raise RuntimeError("surprise")

    monkeypatch.setattr(watch, "run", boom)

    assert watch.main(_main_argv(tmp_path, prompt)) == watch.EXIT_WATCHER_ERROR
    out = capsys.readouterr().out
    assert f"{watch.MARK_WATCHER_ERROR}: RuntimeError: surprise" in out
    assert "Traceback" in out


def test_main_runs_the_session_in_the_working_directory_and_returns_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Fix it.\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    seen: dict[str, object] = {}

    def fake_run(cfg: watch.WatchConfig, driver: object, **kwargs: object) -> int:
        seen.update(cfg=cfg, driver=driver)
        return watch.EXIT_TIMEOUT

    monkeypatch.setattr(watch, "run", fake_run)

    assert watch.main(_main_argv(tmp_path, prompt)) == watch.EXIT_TIMEOUT

    cfg = seen["cfg"]
    assert isinstance(cfg, watch.WatchConfig)
    assert (cfg.issue_number, cfg.branch, cfg.worktree) == (7, BRANCH, Path.cwd())
    assert cfg.prompt_text == "Fix it.\n"
    assert getattr(seen["driver"], "name", None) == "claude-cloud"


def test_stale_prompt_branch_does_not_block_the_run(rig: Rig) -> None:
    aux_branch.push_file_branch(rig.worktree, "fleet-prompt/issue-7-a1", "stale.txt", "stale")
    seen: dict[str, str] = {}

    def session() -> None:
        seen.setdefault(
            "prompt",
            aux_branch.read_file_branch(
                rig.worktree, "fleet-prompt/issue-7-a1", "worker-prompt.md"
            )
            or "",
        )
        rig.session_reports(BLOCKED)

    assert rig.run(FakeDriver(), session) == watch.EXIT_OK

    assert seen["prompt"].endswith("Fix the thing.")
    assert rig.local_outcome() == BLOCKED
    assert rig.remote_branches() == {"main", BRANCH}


def test_stale_outcome_branch_is_not_read_as_the_result(rig: Rig) -> None:
    stale = {"outcome": "blocked", "reason_kind": "stale", "detail": "from an earlier run"}
    aux_branch.push_file_branch(
        rig.worktree, "fleet-outcome/issue-7-a1", "worker-outcome.json", json.dumps(stale)
    )

    assert rig.run(FakeDriver(), lambda: rig.session_reports(BLOCKED)) == watch.EXIT_OK

    assert rig.local_outcome() == BLOCKED
    assert rig.remote_branches() == {"main", BRANCH}


def test_stale_outcome_branch_that_cannot_be_cleared_stops_before_the_start(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watch.aux_branch, "delete_branch", lambda repo, branch, **_kw: False)
    driver = FakeDriver()

    assert rig.run(driver) == watch.EXIT_BRANCH

    assert rig.log[0].startswith(watch.MARK_UNAVAILABLE)
    assert "fleet-outcome/issue-7-a1" in rig.log[0]
    assert driver.started == []
    assert state.load(state.state_path(rig.sessions, 7)) is None


def test_relaunch_that_cannot_stop_the_earlier_session_still_starts_and_says_so(
    rig: Rig,
) -> None:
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
    driver = FakeDriver(delivers=False)

    assert rig.run(driver, lambda: rig.session_reports(BLOCKED, attempt=2)) == watch.EXIT_OK

    marked = [line for line in rig.log if line.startswith(watch.MARK_STOP_UNDELIVERED)]
    assert len(marked) == 1 and "session_old" in marked[0]
    assert driver.started[0][2] == "fleet-issue-7-a2"


def test_a_mirror_that_lands_elsewhere_is_unsettled_then_invalid(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    landed: list[str] = []

    def lands_elsewhere(repo: Path, branch: str, **_kw: object) -> str:
        landed.append(branch)
        return "0" * 40

    monkeypatch.setattr(watch.aux_branch, "fast_forward", lands_elsewhere)
    seen: dict[str, str] = {}

    def session() -> None:
        if seen:
            return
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

    assert rig.run(FakeDriver(), session) == watch.EXIT_OUTCOME_INVALID

    assert len(landed) == watch.HEAD_SETTLE_POLLS + 1
    assert any(
        line.startswith(watch.MARK_OUTCOME_INVALID) and "worktree" in line for line in rig.log
    )
    assert rig.local_outcome() is None
