"""Reaping a dead claude-cloud watcher hands its session to a detached release process.

The reap only starts that process: the stop message and the branch removals run
there, so a hung network call never holds up the fleet's dead-worker sweep. The
second half exercises the watcher's ``--release-only`` mode, the process the
reap starts.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from charlie_work import claude_code, cloud_worker, instrumentation, role_quota_ledger, worker
from charlie_work.cloud_config import CloudConfig
from charlie_work.cloud_session import aux_branch, bootstrap, state, watch
from charlie_work.cloud_session.billing import is_billing_variable
from charlie_work.cloud_session.driver import ClaudeCloudRoutine
from charlie_work.config import OrchestratorConfig
from charlie_work.worker import WorkerView
from charlie_work.worktree import WorktreeInfo

ISSUE = 7
SESSION_ID = "session_01Abc"
EVENT_KIND = "cloud_session_release_started"
RELEASE_ARGV = [
    sys.executable,
    "-P",
    "-m",
    "charlie_work.cloud_session.watch",
    "--release-only",
    "--issue",
    str(ISSUE),
]
PINNED_ARGV = [*RELEASE_ARGV, "--expect-session", SESSION_ID]


@pytest.fixture(autouse=True)
def _close_event_db(tmp_path: Path) -> Any:
    yield
    instrumentation.close_db(tmp_path / "state" / "state.json")


class SpawnRecorder:
    """Stands in for ``subprocess.Popen``: records the call, starts nothing."""

    def __init__(self, error: OSError | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self._error = error

    def __call__(self, args: Any, **kwargs: Any) -> Any:
        self.calls.append((list(args), kwargs))
        if self._error is not None:
            raise self._error
        return object()


@pytest.fixture
def spawns(monkeypatch: pytest.MonkeyPatch) -> SpawnRecorder:
    recorder = SpawnRecorder()
    monkeypatch.setattr(subprocess, "Popen", recorder)
    return recorder


def _record(finished: bool = False) -> state.CloudSessionState:
    return state.CloudSessionState(
        attempt=1,
        session_id=SESSION_ID,
        url="https://claude.ai/code/session_01Abc",
        prompt_branch=f"fleet-prompt/issue-{ISSUE}-a1",
        outcome_branch=f"fleet-outcome/issue-{ISSUE}-a1",
        started_at="2026-12-11T10:00:00+00:00",
        finished=finished,
    )


def _write_sidecar(sessions_dir: Path, adapter_suffix: str, **extra: Any) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"issue-{ISSUE}.{adapter_suffix}.json"
    path.write_text(json.dumps({"issue_number": ISSUE, **extra}), encoding="utf-8")
    return path


def _view(sessions_dir: Path, adapter_kind: str = "claude-cloud") -> WorkerView:
    return WorkerView(
        adapter_kind=adapter_kind,
        issue_number=ISSUE,
        repo_key="",
        pid=999_999,
        started_at="2026-12-11T10:00:00Z",
        process_start_time=None,
        log_path=str(sessions_dir / f"issue-{ISSUE}.cloud.log"),
        worktree_path="",
        error=None,
        failure_kind=None,
        reclaimed=None,
        session_id="watcher-session",
    )


def _events(state_dir: Path) -> list[dict[str, Any]]:
    log = instrumentation.read_event_log(state_dir / "state.json")
    return [event for event in log if event["kind"] == EVENT_KIND]


def test_reap_of_an_unfinished_session_starts_the_release_and_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-travel")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-should-not-travel")
    monkeypatch.setenv("KEEP_ME", "yes")
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), _record())

    _view(sessions_dir).reap_sidecar(sessions_dir, state_dir=state_dir)

    [(argv, kwargs)] = spawns.calls
    assert argv == PINNED_ARGV
    assert [key for key in kwargs["env"] if is_billing_variable(key)] == []
    assert kwargs["env"]["KEEP_ME"] == "yes"
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["cwd"] == str(sessions_dir)
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        assert kwargs["startupinfo"].wShowWindow == subprocess.SW_HIDE
    else:
        assert kwargs["start_new_session"] is True
    [event] = _events(state_dir)
    assert event["payload"] == {"issue_number": ISSUE, "session_id": SESSION_ID}
    assert event["issue_number"] == ISSUE
    assert not sidecar.exists()
    # Only the release process finishes the record.
    assert state.load(state.state_path(sessions_dir, ISSUE)) == _record()


def test_reap_without_a_state_dir_still_starts_the_release(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), _record())

    _view(sessions_dir).reap_sidecar(sessions_dir)

    assert [argv for argv, _ in spawns.calls] == [PINNED_ARGV]
    assert not (tmp_path / "state").exists()


def test_a_finished_session_starts_no_release(tmp_path: Path, spawns: SpawnRecorder) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), _record(finished=True))

    _view(sessions_dir).reap_sidecar(sessions_dir, state_dir=state_dir)

    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()


def test_an_issue_without_a_session_record_starts_no_release(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)

    _view(sessions_dir).reap_sidecar(sessions_dir, state_dir=state_dir)

    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()


def test_a_worker_of_another_adapter_never_touches_the_cloud_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "claude", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), _record())
    loads: list[Path] = []
    monkeypatch.setattr(state, "load", lambda path: loads.append(path))

    _view(sessions_dir, adapter_kind="claude-code").reap_sidecar(sessions_dir, state_dir=state_dir)

    assert loads == []
    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="absent"),
        pytest.param({"release_argv": []}, id="empty"),
        pytest.param({"release_argv": "python -m charlie_work"}, id="a-string"),
        pytest.param({"release_argv": [sys.executable, 7]}, id="a-non-string-part"),
        pytest.param({"release_argv": None}, id="null"),
    ],
)
def test_a_sidecar_without_a_usable_release_argv_warns_and_still_reaps(
    tmp_path: Path,
    spawns: SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
    extra: dict[str, Any],
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "cloud", **extra)
    state.save(state.state_path(sessions_dir, ISSUE), _record())

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir).reap_sidecar(sessions_dir, state_dir=state_dir)

    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(SESSION_ID in r.getMessage() for r in warnings)


def test_a_sidecar_that_cannot_be_read_warns_and_still_reaps(
    tmp_path: Path, spawns: SpawnRecorder, caplog: pytest.LogCaptureFixture
) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    sidecar = sessions_dir / f"issue-{ISSUE}.cloud.json"
    sidecar.write_text("{not json", encoding="utf-8")
    state.save(state.state_path(sessions_dir, ISSUE), _record())

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir).reap_sidecar(sessions_dir)

    assert spawns.calls == []
    assert not sidecar.exists()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_a_release_that_cannot_be_started_warns_and_still_reaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    recorder = SpawnRecorder(error=OSError("no such interpreter"))
    monkeypatch.setattr(subprocess, "Popen", recorder)
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), _record())

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir).reap_sidecar(sessions_dir, state_dir=state_dir)

    assert len(recorder.calls) == 1
    assert _events(state_dir) == []
    assert not sidecar.exists()
    assert any("no such interpreter" in r.getMessage() for r in caplog.records)


def test_an_unexpected_failure_in_the_release_start_never_fails_the_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)

    def boom(path: Path) -> None:
        raise RuntimeError("surprise")

    monkeypatch.setattr(state, "load", boom)

    _view(sessions_dir).reap_sidecar(sessions_dir)

    assert not sidecar.exists()


# --- the release process: ``watch --release-only`` ---------------------------------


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

    def delete_branch(repo: Path, branch: str) -> bool:
        calls.append((repo, branch))
        return True

    monkeypatch.setattr(aux_branch, "delete_branch", delete_branch)
    return calls


def _release_argv(
    tmp_path: Path,
    *,
    repo_root: Path,
    log_file: Path | None = None,
    expect: str | None = None,
) -> list[str]:
    argv = [
        "--release-only",
        "--issue", str(ISSUE),
        "--sessions-dir", str(tmp_path / "sessions"),
        "--repo-root", str(repo_root),
        "--log-file", str(log_file or tmp_path / "release.log"),
        "--claude-command", "claude",
    ]  # fmt: skip
    return argv if expect is None else [*argv, "--expect-session", expect]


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
    state.save(path, _record())
    log_file = tmp_path / "release.log"

    code = watch.main(
        _release_argv(tmp_path, repo_root=repo_root, log_file=log_file, expect=SESSION_ID)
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
    state.save(path, _record())
    log_file = tmp_path / "release.log"

    code = watch.main(_release_argv(tmp_path, repo_root=repo_root, log_file=log_file))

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

    assert watch.main(_release_argv(tmp_path, repo_root=repo_root)) == 0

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

    code = watch.main(_release_argv(tmp_path, repo_root=repo_root, log_file=log_file))

    assert code == watch.EXIT_WATCHER_ERROR
    assert f"{watch.MARK_WATCHER_ERROR}: RuntimeError: surprise" in log_file.read_text(
        encoding="utf-8"
    )


NEWER_SESSION = "session_02Def"


def _newer_record() -> state.CloudSessionState:
    return state.CloudSessionState(
        attempt=2,
        session_id=NEWER_SESSION,
        url="https://claude.ai/code/session_02Def",
        prompt_branch=f"fleet-prompt/issue-{ISSUE}-a2",
        outcome_branch=f"fleet-outcome/issue-{ISSUE}-a2",
        started_at="2026-12-11T10:30:00+00:00",
    )


def test_a_release_pinned_to_another_session_touches_nothing(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, _newer_record())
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

    assert result == _newer_record()
    assert sends.calls == [] and deleted == []
    assert path.read_bytes() == before
    assert [line for line in logged if NEWER_SESSION in line and SESSION_ID in line]


def test_release_only_pinned_to_a_superseded_session_exits_zero_and_changes_nothing(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, _newer_record())
    before = path.read_bytes()

    code = watch.main(_release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID))

    assert code == watch.EXIT_OK
    assert sends.calls == [] and deleted == []
    assert path.read_bytes() == before


def test_a_record_replaced_during_the_release_survives_unchanged(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, _record())
    written: list[bytes] = []

    def a_newer_attempt_starts() -> None:
        state.save(path, _newer_record())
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
    assert result == _newer_record()
    assert len([line for line in logged if path.name in line]) == 1


def test_a_record_removed_during_the_release_is_not_brought_back(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, _record())
    sends.on_send = path.unlink

    result = watch.release_session(
        tmp_path / "sessions", ISSUE, tmp_path / "repo", ClaudeCloudRoutine("", ""), env={}
    )

    assert not path.exists()
    assert result is not None and not result.finished


def test_release_only_exits_zero_when_a_newer_attempt_replaced_the_record(
    tmp_path: Path, sends: SendRecorder, deleted: list[tuple[Path, str]]
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, _record())
    sends.on_send = lambda: state.save(path, _newer_record())

    code = watch.main(_release_argv(tmp_path, repo_root=repo_root, expect=SESSION_ID))

    assert code == watch.EXIT_OK
    assert state.load(path) == _newer_record()


@pytest.mark.parametrize("expected", [None, SESSION_ID], ids=["unpinned", "pinned-to-it"])
def test_a_release_finishes_the_session_it_was_asked_about(
    tmp_path: Path,
    sends: SendRecorder,
    deleted: list[tuple[Path, str]],
    expected: str | None,
) -> None:
    path = state.state_path(tmp_path / "sessions", ISSUE)
    state.save(path, _record())

    result = watch.release_session(
        tmp_path / "sessions",
        ISSUE,
        tmp_path / "repo",
        ClaudeCloudRoutine("", ""),
        env={},
        expected_session_id=expected,
    )

    assert result == _record(finished=True)
    assert state.load(path) == _record(finished=True)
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


# --- the launcher records the release command -------------------------------------


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def fake_create_worktree(repo_root, branch, **kwargs):
        path = tmp_path / "worktrees" / branch.replace("/", "-")
        path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=path, branch=branch, venv_junction=None)

    real_popen_worker = claude_code.popen_worker
    monkeypatch.setattr(claude_code, "create_worktree", fake_create_worktree)
    monkeypatch.setattr(
        claude_code,
        "popen_worker",
        lambda args, **kwargs: real_popen_worker([sys.executable, "-c", "pass"], **kwargs),
    )

    def launch(**cloud: Any) -> tuple[claude_code.ClaudeWorkerRecord, Path, Path]:
        cloud.setdefault("trigger_id", "trig_01Xyz")
        cloud.setdefault("fire_token_env", "FIRE_TOKEN")
        repo_root, sessions_dir = tmp_path / "repo", tmp_path / "sessions"
        repo_root.mkdir(exist_ok=True)
        record = cloud_worker.launch_cloud_worker(
            ISSUE,
            "agent/issue-7-x",
            "Do the thing.",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            config=OrchestratorConfig(cloud=CloudConfig(**cloud)),
        )
        return record, repo_root, sessions_dir

    return launch


def _sidecar(sessions_dir: Path) -> dict[str, Any]:
    return json.loads((sessions_dir / f"issue-{ISSUE}.cloud.json").read_text(encoding="utf-8"))


def test_the_launcher_records_a_release_command_the_watcher_parses(launched: Any) -> None:
    record, repo_root, sessions_dir = launched()

    assert record.error is None
    argv = _sidecar(sessions_dir)[cloud_worker.RELEASE_ARGV_KEY]
    assert argv[:5] == [
        sys.executable,
        "-P",
        "-m",
        "charlie_work.cloud_session.watch",
        "--release-only",
    ]
    args = watch.build_parser().parse_args(argv[4:])
    assert args.release_only is True
    assert args.issue == ISSUE
    assert args.sessions_dir == sessions_dir
    assert args.repo_root == repo_root
    assert "--worktree" not in argv
    assert args.expect_session is None
    assert args.log_file == sessions_dir / f"issue-{ISSUE}.cloud-release.log"
    assert args.claude_command == ["claude"]


def test_the_release_command_carries_the_configured_cli_verbatim_and_no_secret(
    launched: Any,
) -> None:
    record, _, sessions_dir = launched(
        command=("claude", "{weird}"),
        launch_prefix=("secretenv", "run", "FIRE_TOKEN", "--"),
    )

    argv = _sidecar(sessions_dir)[cloud_worker.RELEASE_ARGV_KEY]
    assert argv[0] == sys.executable
    assert watch.build_parser().parse_args(argv[4:]).claude_command == [
        "claude",
        "{weird}",
    ]
    for secret_part in ("secretenv", "FIRE_TOKEN", "trig_01Xyz", "--trigger-id"):
        assert secret_part not in argv


def test_a_launch_that_failed_records_no_release_command(
    launched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_create_worktree(repo_root, branch, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(claude_code, "create_worktree", failing_create_worktree)

    record, _, sessions_dir = launched()

    assert record.error is not None
    assert cloud_worker.RELEASE_ARGV_KEY not in _sidecar(sessions_dir)


def test_a_sidecar_that_cannot_be_stamped_does_not_fail_the_launch(
    launched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path, value: dict[str, Any]) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(cloud_worker, "write_json_atomic", refuse)

    record, _, sessions_dir = launched()

    assert record.error is None and record.pid is not None
    assert cloud_worker.RELEASE_ARGV_KEY not in _sidecar(sessions_dir)


def test_the_recorded_release_command_runs_as_a_real_process(
    launched: Any, tmp_path: Path
) -> None:
    _, _, sessions_dir = launched()
    argv = [*_sidecar(sessions_dir)[cloud_worker.RELEASE_ARGV_KEY], "--expect-session", SESSION_ID]

    proc = subprocess.run(
        argv, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=120
    )

    assert proc.returncode == watch.EXIT_OK, proc.stderr
    log = (sessions_dir / f"issue-{ISSUE}.cloud-release.log").read_text(encoding="utf-8")
    assert f"issue {ISSUE} has no recorded session" in log


def test_the_release_command_survives_the_sidecar_writes_before_the_reap(
    launched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, sessions_dir = launched()
    stored = _sidecar(sessions_dir)[cloud_worker.RELEASE_ARGV_KEY]
    state.save(state.state_path(sessions_dir, ISSUE), _record())
    view = _view(sessions_dir)

    worker.update_worker_log_stat(sessions_dir, view, tool_released_at="2026-12-11T10:00:00Z")
    role_quota_ledger.stamp_session(sessions_dir / f"issue-{ISSUE}.cloud.json", {"role": "worker"})
    claude_code.update_worker_record_with_failure_classification(
        sessions_dir, ISSUE, fallback_kind="stalled", adapter_kind="claude-cloud"
    )
    assert _sidecar(sessions_dir)["failure_kind"] == "stalled"
    recorder = SpawnRecorder()
    monkeypatch.setattr(subprocess, "Popen", recorder)

    view.reap_sidecar(sessions_dir)

    [(spawned_argv, _)] = recorder.calls
    assert spawned_argv == [*stored, "--expect-session", SESSION_ID]
    args = watch.build_parser().parse_args(spawned_argv[4:])
    assert (args.release_only, args.expect_session, args.claude_command) == (
        True,
        SESSION_ID,
        ["claude"],
    )
