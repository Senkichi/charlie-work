# ruff: noqa: F811  (the imported fixtures are re-bound as test parameters)
"""The release process, ``watch --release-only``, and the lock on the session record.

The fleet starts this process when it reaps a watcher whose session never finished
(``tests/test_cloud_session_reap.py``). It, the watcher and the next attempt's watcher
all write the record of that session.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from _cloud_release_fixtures import (  # noqa: F401
    ISSUE,
    NEWER_SESSION,
    SESSION_ID,
    SendRecorder,
    deleted,
    newer_session_record,
    release_argv,
    sends,
    session_record,
)
from charlie_work import state as fleet_state
from charlie_work.cloud_session import aux_branch, bootstrap, state, watch
from charlie_work.cloud_session.billing import is_billing_variable
from charlie_work.cloud_session.driver import ClaudeCloudRoutine


def test_release_only_stops_the_session_and_finishes_the_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-travel")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    log_file = tmp_path / "release.log"

    code = watch.main(
        release_argv(
            tmp_path, repo_root=repo_root, log_file=log_file, expect=SESSION_ID, attempt=1
        )
    )

    assert code == watch.EXIT_OK
    [(session_id, text, cwd, env)] = sends.calls
    assert (session_id, text) == (SESSION_ID, bootstrap.STOP_TEXT)
    assert cwd == repo_root
    assert [key for key in env if is_billing_variable(key)] == []
    record = state.load(path)
    assert record is not None and record.finished
    assert deleted == [
        (repo_root, f"fleet-prompt/issue-{ISSUE}-a1"),
        (repo_root, f"fleet-outcome/issue-{ISSUE}-a1"),
    ]
    assert SESSION_ID in log_file.read_text(encoding="utf-8")


def test_release_only_with_an_undelivered_stop_exits_nonzero_and_keeps_the_record_open(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    sends.delivers = False
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    log_file = tmp_path / "release.log"

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, log_file=log_file))

    assert code == watch.EXIT_STOP_UNDELIVERED
    assert code != watch.EXIT_OK
    record = state.load(path)
    assert record is not None and not record.finished
    assert watch.MARK_STOP_UNDELIVERED in log_file.read_text(encoding="utf-8")


def test_release_only_without_a_record_exits_zero_and_sends_nothing(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    assert watch.main(release_argv(tmp_path, repo_root=repo_root)) == 0

    assert sends.calls == [] and deleted == []


def test_release_only_turns_an_unexpected_error_into_a_watcher_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    log_file = tmp_path / "release.log"

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("surprise")

    monkeypatch.setattr(watch, "release_session", boom)

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, log_file=log_file))

    assert code == watch.EXIT_WATCHER_ERROR
    assert f"{watch.MARK_WATCHER_ERROR}: RuntimeError: surprise" in log_file.read_text(
        encoding="utf-8"
    )


def test_a_release_pinned_to_another_session_touches_nothing(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, newer_session_record())
    before = path.read_bytes()
    logged: list[str] = []

    result = watch.release_session(
        tmp_path / "sessions",
        ISSUE,
        tmp_path / "repo",
        ClaudeCloudRoutine("", ""),
        env={},
        log=logged.append,
        expected_session_id=SESSION_ID,
    )

    assert result == newer_session_record()
    assert sends.calls == [] and deleted == []
    assert path.read_bytes() == before
    assert [line for line in logged if NEWER_SESSION in line and SESSION_ID in line]


def test_release_only_pinned_to_a_superseded_session_exits_zero_and_changes_nothing(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, newer_session_record())
    before = path.read_bytes()

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID, attempt=1))

    assert code == watch.EXIT_OK
    assert sends.calls == [] and deleted == []
    assert path.read_bytes() == before


def test_a_release_pinned_to_another_attempt_of_the_same_session_touches_nothing(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, replace(session_record(), attempt=2))
    before = path.read_bytes()

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID, attempt=1))

    assert code == watch.EXIT_OK
    assert sends.calls == [] and deleted == []
    assert path.read_bytes() == before


def test_a_record_replaced_during_the_release_survives_unchanged(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    written: list[bytes] = []

    def a_newer_attempt_starts() -> None:
        state.save(path, newer_session_record())
        written.append(path.read_bytes())

    sends.on_send = a_newer_attempt_starts
    logged: list[str] = []

    result = watch.release_session(
        tmp_path / "sessions",
        ISSUE,
        tmp_path / "repo",
        ClaudeCloudRoutine("", ""),
        env={},
        log=logged.append,
        expected_session_id=SESSION_ID,
    )

    assert [call[0] for call in sends.calls] == [SESSION_ID]
    assert path.read_bytes() == written[0]
    assert result == newer_session_record()
    assert len([line for line in logged if path.name in line]) == 1


def test_a_record_removed_during_the_release_is_not_brought_back(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    sends.on_send = path.unlink

    result = watch.release_session(
        tmp_path / "sessions", ISSUE, tmp_path / "repo", ClaudeCloudRoutine("", ""), env={}
    )

    assert not path.exists()
    assert result is None


def test_release_only_exits_zero_when_the_record_was_removed_during_the_release(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    sends.on_send = path.unlink

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID, attempt=1))

    assert code == watch.EXIT_OK
    assert not path.exists()


def test_release_only_exits_zero_when_a_newer_attempt_replaced_the_record(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    sends.on_send = lambda: state.save(path, newer_session_record())

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID, attempt=1))

    assert code == watch.EXIT_OK
    assert state.load(path) == newer_session_record()


@pytest.mark.parametrize("expected", [None, SESSION_ID], ids=["unpinned", "pinned-to-it"])
def test_a_release_finishes_the_session_it_was_asked_about(
    tmp_path: Path,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
    expected: str | None,
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())

    result = watch.release_session(
        tmp_path / "sessions",
        ISSUE,
        tmp_path / "repo",
        ClaudeCloudRoutine("", ""),
        env={},
        expected_session_id=expected,
    )

    assert result == session_record(finished=True)
    assert state.load(path) == session_record(finished=True)
    assert [call[:2] for call in sends.calls] == [(SESSION_ID, bootstrap.STOP_TEXT)]
    assert len(deleted) == 2


def test_release_only_needs_a_repo_root(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        watch.main(["--release-only", "--issue", "7", "--sessions-dir", str(tmp_path)])
    assert exit_info.value.code == 2


@pytest.mark.parametrize(
    "missing", ["--branch", "--prompt-path", "--trigger-id", "--fire-token-env"]
)
def test_a_normal_run_still_requires_the_start_arguments(
    tmp_path: Path, missing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    given = {
        "--branch": "agent/issue-7-x",
        "--prompt-path": str(tmp_path / "prompt.md"),
        "--trigger-id": "trigger",
        "--fire-token-env": "TOKEN_ENV",
    }
    argv = ["--issue", "7", "--sessions-dir", str(tmp_path)]
    for flag, value in given.items():
        if flag != missing:
            argv += [flag, value]

    with pytest.raises(SystemExit) as exit_info:
        watch.main(argv)

    assert exit_info.value.code == 2
    assert missing in capsys.readouterr().err


def test_release_arguments_are_refused_outside_release_mode(tmp_path: Path) -> None:
    argv = [
        "--issue", "7",
        "--branch", "agent/issue-7-x",
        "--prompt-path", str(tmp_path / "prompt.md"),
        "--sessions-dir", str(tmp_path),
        "--trigger-id", "trigger",
        "--fire-token-env", "TOKEN_ENV",
        "--repo-root", str(tmp_path),
    ]  # fmt: skip
    with pytest.raises(SystemExit) as exit_info:
        watch.main(argv)
    assert exit_info.value.code == 2


# --- the record is serialised across its writers ----------------------------------


def test_a_newer_attempts_record_saved_while_the_release_writes_is_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
) -> None:
    sessions_dir = tmp_path / "sessions"
    path = state.state_path(sessions_dir, ISSUE)
    state.save(path, session_record())
    real_write = state.write_json_atomic
    second_writers: list[threading.Thread] = []

    def write_while_a_newer_attempt_begins(target: Path, value: object) -> None:
        if not second_writers:
            writer = threading.Thread(target=state.save, args=(path, newer_session_record()))
            second_writers.append(writer)
            writer.start()
            time.sleep(0.3)
        real_write(target, value)

    monkeypatch.setattr(state, "write_json_atomic", write_while_a_newer_attempt_begins)

    released = watch.release_session(
        sessions_dir, ISSUE, tmp_path / "repo", ClaudeCloudRoutine("", ""), env={}
    )
    second_writers[0].join(timeout=10)

    assert released == session_record(finished=True)
    assert not second_writers[0].is_alive()
    assert state.load(path) == newer_session_record()


def test_the_record_is_not_locked_while_the_stop_is_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    monkeypatch.setattr(fleet_state, "_LOCK_TIMEOUT_SECONDS", 0.5)
    held: list[bool] = []

    def probe() -> None:
        try:
            with fleet_state.advisory_file_lock(path):
                held.append(False)
        except fleet_state.StateLockBusy:
            held.append(True)

    sends.on_send = probe

    watch.release_session(
        tmp_path / "sessions", ISSUE, tmp_path / "repo", ClaudeCloudRoutine("", ""), env={}
    )

    assert held == [False]
    assert len(deleted) == 2


def test_a_record_finished_during_the_release_is_not_written_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    writes: list[Path] = []
    real_write = state.write_json_atomic

    def counting_write(target: Path, value: object) -> None:
        writes.append(target)
        real_write(target, value)

    monkeypatch.setattr(state, "write_json_atomic", counting_write)
    sends.on_send = lambda: state.save(path, session_record(finished=True))

    result = watch.release_session(
        tmp_path / "sessions", ISSUE, tmp_path / "repo", ClaudeCloudRoutine("", ""), env={}
    )

    assert result == session_record(finished=True)
    assert writes == [path]


def test_a_record_that_is_locked_too_long_leaves_the_release_unfinished(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, session_record())
    log_file = tmp_path / "release.log"

    def busy(target: Path, recorded: state.CloudSessionState) -> None:
        raise fleet_state.StateLockBusy("held elsewhere")

    monkeypatch.setattr(state, "save_finished", busy)

    code = watch.main(
        release_argv(
            tmp_path, repo_root=repo_root, log_file=log_file, expect=SESSION_ID, attempt=1
        )
    )

    assert code == watch.EXIT_STOP_UNDELIVERED
    assert state.load(path) == session_record()
    assert watch.MARK_WATCHER_ERROR in log_file.read_text(encoding="utf-8")


# --- the fire token never reaches the release process's children ----------------------

TOKEN_ENV = "TOKEN_ENV_PLACEHOLDER"


def _holds_token(env: object) -> bool:
    return any(key.strip().upper() == TOKEN_ENV for key in env)  # type: ignore[attr-defined]


@pytest.fixture
def git_envs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The environment every branch removal is given."""
    seen: list[object] = []

    def delete_branch(repo: Path, branch: str, *, env: object = None) -> bool:
        seen.append(env)
        return True

    monkeypatch.setattr(aux_branch, "delete_branch", delete_branch)
    return seen


@pytest.mark.parametrize("name", [TOKEN_ENV, TOKEN_ENV.lower(), f" {TOKEN_ENV} "])
def test_release_only_removes_the_fire_token_variable_before_any_child_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    git_envs: list[object],
    name: str,
) -> None:
    monkeypatch.setenv(TOKEN_ENV, "s3cret-token-value")
    monkeypatch.setenv("KEEP_ME", "yes")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    state.save(state.state_path(tmp_path / "sessions", ISSUE), session_record())

    code = watch.main(
        release_argv(
            tmp_path, repo_root=repo_root, fire_token_env=name, expect=SESSION_ID, attempt=1
        )
    )

    assert code == watch.EXIT_OK
    [(_, _, _, send_env)] = sends.calls
    assert git_envs, "the branches were removed"
    for env in [send_env, *git_envs]:
        assert not _holds_token(env)
        assert env["KEEP_ME"] == "yes"
    assert not _holds_token(os.environ)


def test_release_only_without_a_token_name_leaves_the_environment_as_it_was(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sends: SendRecorder,
    git_envs: list[object],
) -> None:
    monkeypatch.setenv(TOKEN_ENV, "s3cret-token-value")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    state.save(state.state_path(tmp_path / "sessions", ISSUE), session_record())

    code = watch.main(release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID, attempt=1))

    assert code == watch.EXIT_OK
    [(_, _, _, send_env)] = sends.calls
    assert _holds_token(send_env) and _holds_token(os.environ)
