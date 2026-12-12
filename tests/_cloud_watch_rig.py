"""A real local origin, a fleet worktree on the dispatched branch, and a fake cloud driver.

Shared by the watcher's tests; the cloud session itself is played by a second clone.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from charlie_work.cloud_session import aux_branch, watch
from charlie_work.cloud_session.driver import CloudStart

BRANCH = "agent/issue-7-fix-thing"
BLOCKED = {"outcome": "blocked", "reason_kind": "needs_host", "detail": "needs the host"}


def private_repo(repo: Path, env: Mapping[str, str]) -> str | None:
    """A visibility lookup that finds a private repo, so no test reaches ``gh``."""
    return "PRIVATE"


def git(cwd: Path, *args: str) -> str:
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
        git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(origin))
        self.worktree = root / "worktree"
        git(root, "clone", "--quiet", str(origin), str(self.worktree))
        (self.worktree / "README.md").write_text("seed\n", encoding="utf-8")
        git(self.worktree, "add", "README.md")
        git(self.worktree, "commit", "--quiet", "-m", "seed")
        git(self.worktree, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        git(self.worktree, "checkout", "--quiet", "-b", BRANCH)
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
        self,
        driver: FakeDriver,
        on_sleep: Callable[[], None] | None = None,
        *,
        visibility: Callable[[Path, Mapping[str, str]], str | None] = private_repo,
        **overrides: object,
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
            visibility=visibility,
        )

    def session_commits(self) -> str:
        """The session clones the dispatched branch, commits, and pushes it; returns the head."""
        if not self.vm.exists():
            git(self.vm.parent, "clone", "--quiet", "--branch", BRANCH, str(self._origin), "vm")
        (self.vm / "fix.txt").write_text("fixed\n", encoding="utf-8")
        git(self.vm, "add", "fix.txt")
        git(self.vm, "commit", "--quiet", "-m", "fix: the thing")
        git(self.vm, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
        return git(self.vm, "rev-parse", "HEAD")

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
        lines = git(self.worktree, "ls-remote", "--heads", "origin").splitlines()
        return {line.split("\t")[1].removeprefix("refs/heads/") for line in lines}

    def local_outcome(self) -> dict | None:
        path = self.worktree / ".worker-outcome.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
