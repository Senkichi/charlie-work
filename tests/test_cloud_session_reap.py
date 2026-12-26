"""Reaping a dead claude-cloud watcher hands its session to a detached release process.

The reap only starts that process: the stop message and the branch removals run
there, so a hung network call never holds up the fleet's dead-worker sweep. The
launcher records the command the reap starts; the process itself is covered in
``tests/test_cloud_session_release.py``.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import charlie_work
from _src_ast import parsed
from _cloud_release_fixtures import (
    ISSUE,
    NEWER_SESSION,
    SESSION_ID,
    newer_session_record,
    session_record,
)
from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work import claude_code, cloud_worker, instrumentation, role_quota_ledger, worker
from charlie_work.cloud_config import CloudConfig
from charlie_work.cloud_session import state, watch
from charlie_work.cloud_session.billing import is_billing_variable
from charlie_work.config import OrchestratorConfig
from charlie_work.sidecar_failure import record_sidecar_failure
from charlie_work.worker import WorkerView
from charlie_work.write_gate import WriteGate
from charlie_work.worktree import WorktreeInfo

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
PINNED_ARGV = [*RELEASE_ARGV, "--expect-session", SESSION_ID, "--expect-attempt", "1"]
TOKEN_ENV = "TOKEN_ENV_PLACEHOLDER"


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


def _gate(state_dir: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_dir / "state.json", repo="repo-placeholder")


def _events(state_dir: Path) -> list[dict[str, Any]]:
    log = instrumentation.read_event_log(state_dir / "state.json")
    return [event for event in log if event["kind"] == EVENT_KIND]


@pytest.mark.parametrize("name", [TOKEN_ENV, TOKEN_ENV.lower(), f" {TOKEN_ENV} "])
def test_the_release_process_gets_an_environment_without_the_fire_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder, name: str
) -> None:
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setenv(TOKEN_ENV, "s3cret-token-value")
    monkeypatch.setenv("KEEP_ME", "yes")
    argv = [*RELEASE_ARGV, "--fire-token-env", name]
    _write_sidecar(sessions_dir, "cloud", release_argv=argv)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    _view(sessions_dir).reap_sidecar(sessions_dir)

    [(spawned, kwargs)] = spawns.calls
    assert spawned == [*argv, "--expect-session", SESSION_ID, "--expect-attempt", "1"]
    assert [key for key in kwargs["env"] if key.strip().upper() == TOKEN_ENV] == []
    assert kwargs["env"]["KEEP_ME"] == "yes"
    assert os.environ[TOKEN_ENV] == "s3cret-token-value", "the daemon's own environment is kept"


def test_a_release_command_with_no_token_name_gets_the_environment_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setenv(TOKEN_ENV, "s3cret-token-value")
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    _view(sessions_dir).reap_sidecar(sessions_dir)

    [(_, kwargs)] = spawns.calls
    assert kwargs["env"][TOKEN_ENV] == "s3cret-token-value"


def test_reap_of_an_unfinished_session_starts_the_release_and_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-travel")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-should-not-travel")
    monkeypatch.setenv("KEEP_ME", "yes")
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir))

    [(argv, kwargs)] = spawns.calls
    assert argv == PINNED_ARGV
    assert [key for key in kwargs["env"] if is_billing_variable(key)] == []
    assert kwargs["env"]["KEEP_ME"] == "yes"
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert Path(kwargs["stderr"].name) == cloud_worker.release_log_path(sessions_dir, ISSUE)
    assert kwargs["stderr"].mode == "ab"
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
    assert state.load(state.state_path(sessions_dir, ISSUE)) == session_record()


def test_the_release_log_keeps_what_an_earlier_release_wrote(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())
    log = cloud_worker.release_log_path(sessions_dir, ISSUE)
    log.write_text("earlier release", encoding="utf-8")

    _view(sessions_dir).reap_sidecar(sessions_dir)

    assert log.read_text(encoding="utf-8") == "earlier release"


def test_a_release_log_that_cannot_be_opened_still_starts_the_release(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())
    cloud_worker.release_log_path(sessions_dir, ISSUE).mkdir()

    _view(sessions_dir).reap_sidecar(sessions_dir)

    [(argv, kwargs)] = spawns.calls
    assert argv == PINNED_ARGV
    assert kwargs["stderr"] == subprocess.DEVNULL


def test_the_release_is_pinned_to_the_attempt_it_saw(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), newer_session_record())

    _view(sessions_dir).reap_sidecar(sessions_dir)

    [(argv, _)] = spawns.calls
    assert argv[-4:] == ["--expect-session", NEWER_SESSION, "--expect-attempt", "2"]


def test_an_unfinished_record_with_no_session_id_starts_no_release(
    tmp_path: Path, spawns: SpawnRecorder, caplog: pytest.LogCaptureFixture
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), replace(session_record(), session_id=""))

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir))

    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()
    assert any("no session id" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("adapter_kind", ["claude-cloud", "claude-code"])
def test_a_cloud_launcher_that_cannot_be_imported_never_breaks_a_reap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawns: SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
    adapter_kind: str,
) -> None:
    sessions_dir = tmp_path / "sessions"
    suffix = "cloud" if adapter_kind == "claude-cloud" else "claude"
    sidecar = _write_sidecar(sessions_dir, suffix, release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())
    monkeypatch.delattr(charlie_work, "cloud_worker")
    monkeypatch.setitem(sys.modules, "charlie_work.cloud_worker", None)

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir, adapter_kind=adapter_kind).reap_sidecar(sessions_dir)

    assert spawns.calls == []
    assert not sidecar.exists()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_reap_without_a_state_dir_still_starts_the_release(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    _view(sessions_dir).reap_sidecar(sessions_dir)

    assert [argv for argv, _ in spawns.calls] == [PINNED_ARGV]
    assert not (tmp_path / "state").exists()


def test_a_dry_run_gate_starts_the_release_but_emits_no_event(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir, dry_run=True))

    assert [argv for argv, _ in spawns.calls] == [PINNED_ARGV]
    assert _events(state_dir) == []


def test_a_write_gate_that_is_not_one_is_refused_before_anything_starts(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir = tmp_path / "sessions"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    with pytest.raises(TypeError, match="write_gate"):
        cloud_worker.release_on_reap(
            sidecar,
            sessions_dir,
            ISSUE,
            write_gate=object(),  # type: ignore[arg-type]
        )

    assert spawns.calls == []


def test_the_dead_worker_sweep_hands_its_write_gate_to_every_reap_that_names_a_state_dir() -> None:
    """The sweep's two reap sites are the only ones that name a state dir, so they carry the event."""
    source = Path(charlie_work.__file__).parent / "dead_worker_sweep" / "dead_sessions.py"
    calls = [
        node
        for node in ast.walk(parsed(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "reap_sidecar"
    ]

    assert len(calls) == 2
    for call in calls:
        keywords = {keyword.arg for keyword in call.keywords}
        assert {"state_dir", "write_gate"} <= keywords


def test_a_finished_session_starts_no_release(tmp_path: Path, spawns: SpawnRecorder) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record(finished=True))

    _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir))

    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()


def test_an_issue_without_a_session_record_starts_no_release(
    tmp_path: Path, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "cloud", release_argv=RELEASE_ARGV)

    _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir))

    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()


def test_a_worker_of_another_adapter_never_touches_the_cloud_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawns: SpawnRecorder
) -> None:
    sessions_dir, state_dir = tmp_path / "sessions", tmp_path / "state"
    sidecar = _write_sidecar(sessions_dir, "claude", release_argv=RELEASE_ARGV)
    state.save(state.state_path(sessions_dir, ISSUE), session_record())
    loads: list[Path] = []
    monkeypatch.setattr(state, "load", lambda path: loads.append(path))

    _view(sessions_dir, adapter_kind="claude-code").reap_sidecar(
        sessions_dir, write_gate=_gate(state_dir)
    )

    assert loads == []
    assert spawns.calls == []
    assert _events(state_dir) == []
    assert not sidecar.exists()


# Issue #3937 ci-fleet dedupe: the report scored the four flagged rows "equal"
# to [a-non-string-part] because every rejection funnels into the same
# `argv is None` warning path in `_stored_release_argv`. The shared assertions
# are not interchangeable coverage: the kept row presents only a non-empty list
# with a non-string member, while each flagged row presents a sidecar shape the
# kept row never does.
# - absent asserts the no-release reap behavior when no command was recorded.
# - empty asserts it for an empty command, which must not become the executable
#   argv prefix.
# - a-string asserts it for a scalar string container; a string iterates as
#   strings, so the element check alone cannot reject it.
# - null asserts it for explicit JSON null rather than a recorded command.
# Keep every leaf id: removing one fails the collect-only gate (#1538) without
# the operator-applied collect-gate-exempt label.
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
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir))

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
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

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
    state.save(state.state_path(sessions_dir, ISSUE), session_record())

    with caplog.at_level(logging.WARNING):
        _view(sessions_dir).reap_sidecar(sessions_dir, write_gate=_gate(state_dir))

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


# --- the launcher records the release command -------------------------------------


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def fake_create_worktree(repo_root, branch, **kwargs):
        path = tmp_path / "worktrees" / branch.replace("/", "-")
        path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=path, branch=branch, venv_junction=None)

    real_popen_worker = claude_code.popen_worker
    monkeypatch.setattr(launch_checkout, "create_worktree", fake_create_worktree)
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
        launch_prefix=("secret-wrapper", "run", "FIRE_TOKEN", "--"),
    )

    argv = _sidecar(sessions_dir)[cloud_worker.RELEASE_ARGV_KEY]
    assert argv[0] == sys.executable
    assert watch.build_parser().parse_args(argv[4:]).claude_command == [
        "claude",
        "{weird}",
    ]
    for secret_part in ("secret-wrapper", "trig_01Xyz", "--trigger-id"):
        assert secret_part not in argv
    # The variable's name is not a secret; it is how the release drops the token.
    assert argv.count("FIRE_TOKEN") == 1
    assert argv[argv.index("FIRE_TOKEN") - 1] == "--fire-token-env"


def test_a_launch_that_failed_records_no_release_command(
    launched: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_create_worktree(repo_root, branch, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(launch_checkout, "create_worktree", failing_create_worktree)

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
    record, _, sessions_dir = launched()
    Path(record.log_path).write_text(f"{watch.WATCHER_BANNER}\n", encoding="utf-8")
    stored = _sidecar(sessions_dir)[cloud_worker.RELEASE_ARGV_KEY]
    state.save(state.state_path(sessions_dir, ISSUE), session_record())
    view = _view(sessions_dir)

    worker.update_worker_log_stat(sessions_dir, view, tool_released_at="2026-12-11T10:00:00Z")
    role_quota_ledger.stamp_session(sessions_dir / f"issue-{ISSUE}.cloud.json", {"role": "worker"})
    record_sidecar_failure("claude-cloud", sessions_dir, ISSUE, fallback_kind="stalled")
    assert _sidecar(sessions_dir)["failure_kind"] == "stalled"
    recorder = SpawnRecorder()
    monkeypatch.setattr(subprocess, "Popen", recorder)

    view.reap_sidecar(sessions_dir)

    [(spawned_argv, _)] = recorder.calls
    assert spawned_argv == [*stored, "--expect-session", SESSION_ID, "--expect-attempt", "1"]
    args = watch.build_parser().parse_args(spawned_argv[4:])
    assert (args.release_only, args.expect_session, args.claude_command) == (
        True,
        SESSION_ID,
        ["claude"],
    )
