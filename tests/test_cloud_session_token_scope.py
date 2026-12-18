"""The fire token reaches the watcher process and the fire request, and nothing else.

A secret-store launch prefix puts the token variable into the watcher's
environment. The watcher takes the value into its driver and removes the
variable before any child process (git, the claude CLI and the hooks both run)
starts.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from charlie_work.cloud_session import aux_branch, state, visibility, watch
from charlie_work.cloud_session.driver import ClaudeCloudRoutine
from charlie_work.cloud_session.secret_env import take_variable
from charlie_work.subprocess_runner import RunResult

TOKEN_ENV = "TOKEN_ENV_PLACEHOLDER"
TOKEN = "s3cret-token-value"
ISSUE = 7
BRANCH = "agent/issue-7-fix-thing"
_FIRE_REPLY = '{"claude_code_session_id":"cse_new","claude_code_session_url":"https://x/cse_new"}'


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


# --- take_variable --------------------------------------------------------------------


def test_take_variable_returns_the_value_and_removes_the_variable() -> None:
    environ = {"PATH": "p", TOKEN_ENV: TOKEN}

    assert take_variable(environ, TOKEN_ENV) == TOKEN
    assert environ == {"PATH": "p"}


@pytest.mark.parametrize("spelling", [TOKEN_ENV.lower(), f" {TOKEN_ENV} ", TOKEN_ENV.title()])
def test_take_variable_matches_the_name_as_billing_does(spelling: str) -> None:
    environ = {spelling: TOKEN, "PATH": "p"}

    assert take_variable(environ, TOKEN_ENV) == TOKEN
    assert environ == {"PATH": "p"}


def test_take_variable_removes_every_spelling_and_returns_the_exact_one() -> None:
    environ = {TOKEN_ENV.lower(): "other", TOKEN_ENV: TOKEN}

    assert take_variable(environ, TOKEN_ENV) == TOKEN
    assert environ == {}


@pytest.mark.parametrize("name", ["", "   "])
def test_take_variable_with_no_name_takes_nothing(name: str) -> None:
    environ = {"": "x", "PATH": "p"}

    assert take_variable(environ, name) == ""
    assert environ == {"": "x", "PATH": "p"}


def test_take_variable_of_an_unset_name_is_empty() -> None:
    environ = {"PATH": "p"}

    assert take_variable(environ, TOKEN_ENV) == ""
    assert environ == {"PATH": "p"}


# --- the driver ------------------------------------------------------------------------


def test_the_driver_fires_with_the_token_it_was_given_not_the_one_in_env(tmp_path: Path) -> None:
    posts: list[Mapping[str, str]] = []

    def post(url: str, headers: Mapping[str, str], body: bytes, timeout: float):
        posts.append(dict(headers))
        return 200, _FIRE_REPLY

    routine = ClaudeCloudRoutine("trig", TOKEN_ENV, token=TOKEN, post=post)

    start = routine.start("fleet-prompt/x", cwd=tmp_path, session_name="n", env={})

    assert start.ok
    assert posts[0]["Authorization"] == f"Bearer {TOKEN}"


def test_the_driver_without_a_token_fires_nothing(tmp_path: Path) -> None:
    posts: list[object] = []
    routine = ClaudeCloudRoutine("trig", TOKEN_ENV, post=lambda *a: posts.append(a) or (200, ""))

    start = routine.start("fleet-prompt/x", cwd=tmp_path, session_name="n", env={TOKEN_ENV: TOKEN})

    assert not start.ok
    assert TOKEN_ENV in start.output
    assert posts == []


# --- the watcher's start path ---------------------------------------------------------


def _effective(env: Mapping[str, str] | None) -> Mapping[str, str]:
    """What a child started with ``env`` sees: None means the parent's own environment."""
    return os.environ if env is None else env


def _holds_token(env: Mapping[str, str] | None) -> bool:
    return any(
        key.strip().upper() == TOKEN_ENV or value == TOKEN
        for key, value in _effective(env).items()
    )


@pytest.fixture(scope="module")
def started_watcher(tmp_path_factory: pytest.TempPathFactory):
    """Run ``watch.main`` against a real origin with an earlier unfinished session.

    Returns the git environments, the CLI environments, the fire headers, the
    visibility lookup's environments, and whether the watcher had removed the token
    from its own process environment when it returned. The session never reports, so
    the run ends at its deadline.

    Module-scoped: the six consumers only read the one run's artifacts, so the
    arrangement and the deadline run are paid once per module instead of once
    per test (ledger #3827). Module fixtures run outside the function-scoped
    git-isolation fixture, so apply its ``GIT_CONFIG_*`` values here; otherwise
    deep Windows basetemp paths can fail object writes.
    """
    with pytest.MonkeyPatch.context() as monkeypatch:
        result = _started_watcher_run(tmp_path_factory, monkeypatch)
    yield result


def _started_watcher_run(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
):
    from _git_templates import GIT_CONFIG_ENV

    for key, value in GIT_CONFIG_ENV.items():
        monkeypatch.setenv(key, value)
    tmp_path = tmp_path_factory.mktemp("started-watcher")
    origin = tmp_path / "origin.git"
    worktree = tmp_path / "worktree"
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(origin))
    _git(tmp_path, "clone", "--quiet", str(origin), str(worktree))
    (worktree / "README.md").write_text("seed\n", encoding="utf-8")
    _git(worktree, "add", "README.md")
    _git(worktree, "commit", "--quiet", "-m", "seed")
    _git(worktree, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    _git(worktree, "checkout", "--quiet", "-b", BRANCH)
    sessions = tmp_path / "sessions"
    state.save(
        state.state_path(sessions, ISSUE),
        state.CloudSessionState(
            attempt=1,
            session_id="cse_old",
            url="https://x/cse_old",
            prompt_branch="fleet-prompt/issue-7-a1",
            outcome_branch="fleet-outcome/issue-7-a1",
            started_at="2026-01-01T00:00:00+00:00",
        ),
    )
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Fix it.\n", encoding="utf-8")

    git_envs: list[Mapping[str, str] | None] = []
    cli_envs: list[Mapping[str, str] | None] = []
    fires: list[Mapping[str, str]] = []
    gh_envs: list[Mapping[str, str] | None] = []
    real_run = subprocess.run

    def spy_git(argv: list[str], **kwargs: Any) -> Any:
        git_envs.append(kwargs.get("env"))
        return real_run(argv, **kwargs)

    def spy_cli(argv: list[str], **kwargs: Any) -> Any:
        cli_envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    def fire(url: str, headers: Mapping[str, str], body: bytes, timeout: float):
        fires.append(dict(headers))
        return 200, _FIRE_REPLY

    def spy_gh(argv: list[str], **kwargs: Any) -> RunResult:
        gh_envs.append(kwargs.get("base_env"))
        return RunResult(returncode=0, stdout='{"visibility":"PRIVATE"}', stderr="")

    monkeypatch.setattr(aux_branch.subprocess, "run", spy_git)
    monkeypatch.setattr(visibility, "run_captured", spy_gh)
    monkeypatch.setattr(visibility, "repo_slug", lambda repo: "owner-placeholder/repo-placeholder")
    monkeypatch.setattr(
        watch,
        "ClaudeCloudRoutine",
        lambda trigger_id, token_env, command, **kwargs: ClaudeCloudRoutine(
            trigger_id, token_env, command, run=spy_cli, post=fire, **kwargs
        ),
    )
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.chdir(worktree)
    argv = [
        "--issue", str(ISSUE),
        "--branch", BRANCH,
        "--prompt-path", str(prompt),
        "--sessions-dir", str(sessions),
        "--trigger-id", "trigger-placeholder",
        "--fire-token-env", TOKEN_ENV,
        "--poll-seconds", "0",
        "--max-session-minutes", "0.0002",
    ]  # fmt: skip
    code = watch.main(argv)
    token_removed = TOKEN_ENV not in os.environ
    return code, git_envs, cli_envs, fires, gh_envs, token_removed


def test_started_watcher_is_module_scoped() -> None:
    """One deadline run serves every consumer; function scope would re-run it per test."""
    marker = getattr(started_watcher, "_fixture_function_marker", None)
    assert marker is not None and marker.scope == "module"


def test_the_watcher_ran_the_session_to_its_deadline(started_watcher) -> None:
    code, git_envs, cli_envs, fires, gh_envs, _token_removed = started_watcher

    assert code == watch.EXIT_TIMEOUT
    assert len(gh_envs) == 1
    assert len(git_envs) > 5
    assert len(cli_envs) == 2  # the earlier session's stop, then this session's stop
    assert len(fires) == 1


def test_no_git_child_inherits_the_token(started_watcher) -> None:
    _code, git_envs, _cli, _fires, _gh, _token_removed = started_watcher

    assert [env for env in git_envs if _holds_token(env)] == []


def test_no_cli_child_inherits_the_token(started_watcher) -> None:
    _code, _git_envs, cli_envs, _fires, _gh, _token_removed = started_watcher

    assert [env for env in cli_envs if _holds_token(env)] == []


def test_the_visibility_lookup_does_not_inherit_the_token(started_watcher) -> None:
    _code, _git, _cli, _fires, gh_envs, _token_removed = started_watcher

    assert gh_envs and all(env and not _holds_token(env) for env in gh_envs)


def test_the_fire_still_carries_the_token(started_watcher) -> None:
    _code, _git, _cli, fires, _gh, _token_removed = started_watcher

    assert fires[0]["Authorization"] == f"Bearer {TOKEN}"


def test_the_watchers_own_environment_no_longer_holds_the_token(started_watcher) -> None:
    _code, _git, _cli, _fires, _gh, token_removed = started_watcher

    assert token_removed


def test_git_children_get_an_explicit_environment_without_billing_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Mapping[str, str] | None] = []

    def spy(argv: list[str], **kwargs: Any) -> Any:
        seen.append(kwargs.get("env"))
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(aux_branch.subprocess, "run", spy)

    aux_branch.push_head(tmp_path, "b", env={"PATH": "p"})
    aux_branch.delete_branch(tmp_path, "b", env={"PATH": "p"})
    aux_branch.remote_heads(tmp_path, ["b"], env={"PATH": "p"})
    aux_branch.read_file_branch(tmp_path, "b", "f", env={"PATH": "p"})
    aux_branch.fast_forward(tmp_path, "b", env={"PATH": "p"})

    assert seen
    assert all(env == {"PATH": "p"} for env in seen)
