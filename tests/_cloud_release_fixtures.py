"""Shared pieces of the cloud release tests: session records, a stand-in for the CLI stop, argv."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from charlie_work.cloud_session import aux_branch, state
from charlie_work.cloud_session.driver import ClaudeCloudRoutine

ISSUE = 7
SESSION_ID = "session_01Abc"
NEWER_SESSION = "session_02Def"


def session_record(finished: bool = False) -> state.CloudSessionState:
    return state.CloudSessionState(
        attempt=1,
        session_id=SESSION_ID,
        url="https://claude.ai/code/session_01Abc",
        prompt_branch=f"fleet-prompt/issue-{ISSUE}-a1",
        outcome_branch=f"fleet-outcome/issue-{ISSUE}-a1",
        started_at="2026-12-11T10:00:00+00:00",
        finished=finished,
    )


def newer_session_record() -> state.CloudSessionState:
    return state.CloudSessionState(
        attempt=2,
        session_id=NEWER_SESSION,
        url="https://claude.ai/code/session_02Def",
        prompt_branch=f"fleet-prompt/issue-{ISSUE}-a2",
        outcome_branch=f"fleet-outcome/issue-{ISSUE}-a2",
        started_at="2026-12-11T10:30:00+00:00",
    )


class SendRecorder:
    """Stands in for ``ClaudeCloudRoutine.send``; ``on_send`` runs while the stop is in flight."""

    def __init__(self, delivers: bool = True) -> None:
        self.delivers = delivers
        self.on_send: Callable[[], None] | None = None
        self.calls: list[tuple[str, str, Path, dict[str, str]]] = []

    def __call__(self, session_id: str, text: str, *, cwd: Path, env: Any) -> bool:
        self.calls.append((session_id, text, cwd, dict(env)))
        if self.on_send is not None:
            self.on_send()
        return self.delivers


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> SendRecorder:
    recorder = SendRecorder()
    monkeypatch.setattr(ClaudeCloudRoutine, "send", recorder)
    return recorder


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, str]]:
    calls: list[tuple[Path, str]] = []

    def delete_branch(repo: Path, branch: str, **_kw: object) -> bool:
        calls.append((repo, branch))
        return True

    monkeypatch.setattr(aux_branch, "delete_branch", delete_branch)
    return calls


def release_argv(
    tmp_path: Path,
    *,
    repo_root: Path,
    log_file: Path | None = None,
    expect: str | None = None,
    attempt: int | None = None,
    fire_token_env: str | None = None,
) -> list[str]:
    argv = [
        "--release-only",
        "--issue", str(ISSUE),
        "--sessions-dir", str(tmp_path / "sessions"),
        "--repo-root", str(repo_root),
        "--log-file", str(log_file or tmp_path / "release.log"),
        "--claude-command", "claude",
    ]  # fmt: skip
    if fire_token_env is not None:
        argv[argv.index("--claude-command") : argv.index("--claude-command")] = [
            "--fire-token-env",
            fire_token_env,
        ]
    if expect is not None:
        argv += ["--expect-session", expect]
    if attempt is not None:
        argv += ["--expect-attempt", str(attempt)]
    return argv
