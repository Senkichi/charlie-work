"""Characterize the post-spawn launch tail at its three production sites.

The same tail -- process start time, Terminal-record watcher, Writer marker,
launch INFO line where present, Sidecar write -- currently exists in
``claude_code.launch_claude_worker``, ``devin_shell.launch_devin_session`` and
``devin_review_resume.resume_exec_rejected_review``. These tests pin the
copies as they are today so a later extraction has a behavioural oracle.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _claude_adapter_fixtures import (
    _install_fake_create_worktree as _install_fake_claude_worktree,
)
from _devin_shell_fixtures import (
    _install_fake_create_worktree as _install_fake_devin_worktree,
)
from _fakes_github import FakeGitHub

from charlie_work.adapter_launch import checkout as launch_checkout
import charlie_work.process_utils as process_utils
from charlie_work import (
    atomic_write,
    claude_code,
    devin_review_resume,
    devin_shell,
    foreign_worktree,
    launch_events,
)
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.host.fakes import FakeClock
from charlie_work.paths import runtime_paths
from charlie_work.worktree import WorktreeInfo

ISSUE = 41
PR = 2087
BRANCH = "agent/issue-41-x"
PID = 4242
START_TIME = 1_700_000_000.0
STARTED_AT = "2026-01-02T03:04:05Z"
FIXED_UUID = uuid.UUID("12345678-1234-5678-1234-567812345678")
WORKER_ENV = {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2", "UV_NO_SYNC": "1"}

_CLAUDE_KINDS = {"claude-code", "api", "opencode"}
_SUFFIXES = {"claude-code": "claude", "api": "api", "opencode": "opencode"}


class _FakeProcess:
    pid = PID
    returncode = 0

    def poll(self) -> int:
        return 0

    def wait(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a launch must never block on the worker")

    communicate = wait


class _TailControl:
    """Mutable switches for the fakes installed by ``_install_tail``."""

    def __init__(self, logger: logging.Logger, handler: logging.Handler, level: int) -> None:
        self.logger = logger
        self.handler = handler
        self.level = level
        self.marker_error: OSError | None = None
        self.watcher_error: RuntimeError | None = None
        self.start_time_error: OSError | None = None
        self.fail_success_sidecar = False
        self.info_records: list[logging.LogRecord] = []
        self.sidecar_payloads: list[tuple[Path, dict[str, Any]]] = []

    def close(self) -> None:
        self.logger.removeHandler(self.handler)
        self.logger.setLevel(self.level)


class _LaunchInfoHandler(logging.Handler):
    def __init__(self, events: list[Any], control: _TailControl | None = None) -> None:
        super().__init__()
        self.events = events
        self.control = control

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("worker launch:"):
            self.events.append("info")
            if self.control is not None:
                self.control.info_records.append(record)


def _event_names(events: list[Any]) -> list[str]:
    return [event if isinstance(event, str) else str(event[0]) for event in events]


def _install_tail(
    monkeypatch: pytest.MonkeyPatch, site: str, events: list[Any], *, watcher: bool = True
) -> _TailControl:
    """Install the ordered tail recorders for one launch site.

    Every patch of a post-spawn-tail seam lives here so the extraction PR has
    one test-side patch surface to move with the production seam.
    """
    if site in _CLAUDE_KINDS:
        module = claude_code
        watcher_name = "start_terminal_status_watcher"
        writer_name = "_write_json_atomic"
        logger_name = "charlie_work.claude_code"
    elif site == "devin-shell":
        module = devin_shell
        watcher_name = "maybe_start_terminal_status_watcher"
        writer_name = "_write_json"
        logger_name = "charlie_work.devin_shell"
    else:
        module = devin_review_resume
        watcher_name = "maybe_start_terminal_status_watcher"
        writer_name = "_write_json"
        logger_name = "charlie_work.devin_review_resume"

    site_logger = logging.getLogger(logger_name)
    old_level = site_logger.level
    control = _TailControl(site_logger, logging.NullHandler(), old_level)
    handler = _LaunchInfoHandler(events, control)
    control.handler = handler
    site_logger.addHandler(handler)
    site_logger.setLevel(logging.INFO)

    def fake_start_time(pid: int) -> float:
        events.append("start_time")
        if control.start_time_error is not None:
            raise control.start_time_error
        return START_TIME

    def fake_watcher(process: Any, *args: Any, **kwargs: Any) -> None:
        events.append(("watcher", kwargs["worktree_path"]))
        if control.watcher_error is not None:
            raise control.watcher_error
        return None

    def fake_marker(
        worktree_path: Path,
        pid: int,
        session_id: str,
        kind: str = "worker",
        *,
        process_start_time: float | None = None,
    ) -> None:
        events.append(("marker", session_id))
        if control.marker_error is not None:
            raise control.marker_error
        foreign_worktree.write_worktree_marker(
            worktree_path,
            pid,
            session_id,
            kind,
            process_start_time=process_start_time,
        )

    def fake_sidecar_write(path: Path, value: dict[str, Any]) -> None:
        error = value.get("error") if isinstance(value, dict) else None
        if site in _CLAUDE_KINDS:
            is_sidecar = any(
                path.name == f"issue-{ISSUE}.{suffix}.json" for suffix in _SUFFIXES.values()
            )
        else:
            is_sidecar = path.stem.startswith("issue-") and path.stem[6:].isdigit()
        if is_sidecar:
            events.append(("sidecar", error))
            control.sidecar_payloads.append((path, value))
        if is_sidecar and error is None and control.fail_success_sidecar:
            raise PermissionError(5, "denied", str(path))
        atomic_write.write_json_atomic(path, value)

    def fake_kill(pid: int, *args: Any, **kwargs: Any) -> list[int]:
        events.append(("kill", pid))
        return [pid]

    def fake_launch_failed(*args: Any, **kwargs: Any) -> None:
        events.append(("launch_failed", kwargs["error_class"]))

    monkeypatch.setattr(module, "_get_process_start_time", fake_start_time)
    if watcher:
        monkeypatch.setattr(module, watcher_name, fake_watcher)
    monkeypatch.setattr(module, "write_worktree_marker", fake_marker)
    monkeypatch.setattr(module, writer_name, fake_sidecar_write)
    monkeypatch.setattr(process_utils, "kill_process_tree", fake_kill)
    monkeypatch.setattr(launch_events, "emit_launch_failed", fake_launch_failed)
    return control


def _install_fake_popen(monkeypatch, module, captured) -> None:
    def fake_popen(command: Any, *args: Any, **kwargs: Any) -> _FakeProcess:
        captured["argv"] = list(command)
        captured["kwargs"] = dict(kwargs)
        return _FakeProcess()

    monkeypatch.setattr(module, "popen_worker", fake_popen)


def _install_remove_recorders(monkeypatch, module, events) -> None:
    def remove_worktree_recorder(*args: Any, **kwargs: Any) -> bool:
        events.append(("remove", "remove_worktree"))
        return True

    def remove_review_checkout_recorder(*args: Any, **kwargs: Any) -> bool:
        events.append(("remove", "remove_review_checkout"))
        return True

    monkeypatch.setattr(launch_checkout, "remove_worktree", remove_worktree_recorder)
    monkeypatch.setattr(launch_checkout, "remove_review_checkout", remove_review_checkout_recorder)


def _install_fake_review_checkout(monkeypatch, module) -> None:
    def fake_create_review_checkout(
        repo_root: Path,
        pr_number: int,
        head_sha: str,
        *,
        reviews_dir: Path,
        **kwargs: Any,
    ) -> WorktreeInfo:
        checkout = reviews_dir / f"pr-{pr_number}"
        checkout.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=checkout, branch=head_sha, venv_junction=None)

    monkeypatch.setattr(launch_checkout, "create_review_checkout", fake_create_review_checkout)


def _launch_arrangement(monkeypatch, tmp_path, site, mode, events) -> SimpleNamespace:
    module = claude_code if site in _CLAUDE_KINDS else devin_shell
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    captured: dict[str, Any] = {}

    if mode == "worker":
        if site in _CLAUDE_KINDS:
            _install_fake_claude_worktree(monkeypatch, tmp_path)
        else:
            _install_fake_devin_worktree(monkeypatch, tmp_path)
        worktree_path = tmp_path / "worktrees" / "agent-issue-41-x"
    else:
        _install_fake_review_checkout(monkeypatch, module)
        worktree_path = sessions_dir / "pr-41"

    _install_remove_recorders(monkeypatch, module, events)
    _install_fake_popen(monkeypatch, module, captured)
    prompt_path = tmp_path / "prompt.md"
    if site == "devin-shell":
        prompt_path.write_text("review or implement the change\n", encoding="utf-8")
    return SimpleNamespace(
        module=module,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        worktree_path=worktree_path,
        prompt_path=prompt_path,
        captured=captured,
    )


def _invoke_launch(arrangement: SimpleNamespace, site: str, mode: str) -> Any:
    review = mode == "reviewer"
    if site in _CLAUDE_KINDS:
        kwargs: dict[str, Any] = {
            "repo_root": arrangement.repo_root,
            "sessions_dir": arrangement.sessions_dir,
            "env": dict(WORKER_ENV),
            "adapter_kind": site,
        }
        if review:
            kwargs.update({"review": True, "head_sha": "abc123"})
        return claude_code.launch_claude_worker(ISSUE, BRANCH, "prompt", **kwargs)
    kwargs = {
        "repo_root": arrangement.repo_root,
        "sessions_dir": arrangement.sessions_dir,
        "worker_env": dict(WORKER_ENV),
    }
    if review:
        kwargs.update({"review": True, "head_sha": "abc123"})
    return devin_shell.launch_devin_session(ISSUE, BRANCH, arrangement.prompt_path, **kwargs)


def _resume_rig(monkeypatch, tmp_path, *, seed_session_id) -> SimpleNamespace:
    from charlie_work.workflow import OrchestratorApp

    reviews_dir = tmp_path / "reviews"
    reviews_dir.mkdir()
    checkout = reviews_dir / "pr-2087"
    checkout.mkdir()
    log_path = reviews_dir / "issue-2087.log"
    log_path.write_text(
        "warning: rejected a tool call that requires confirmation. "
        "Running in non-interactive mode.\n",
        encoding="utf-8",
    )
    sidecar = {
        "issue_number": PR,
        "branch": "agent/issue-2081-x",
        "worktree_path": str(checkout),
        "prompt_path": str(reviews_dir / "p.md"),
        "command": ["devin", "--model", "swe-2-high", "--print"],
        "pid": 40001,
        "started_at": "2026-09-30T18:18:26Z",
        "log_path": str(log_path),
        "process_start_time": 1_790_792_306.5,
    }
    if seed_session_id is not None:
        sidecar["session_id"] = seed_session_id
    (reviews_dir / "issue-2087.json").write_text(json.dumps(sidecar), encoding="utf-8")
    monkeypatch.setattr(
        devin_review_resume,
        "run_captured",
        lambda *args, **kwargs: SimpleNamespace(
            ok=True,
            stdout=json.dumps([{"id": "sess-1", "last_activity_at": 4_000_000_000}]),
            returncode=0,
        ),
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *args, **kwargs: False)
    captured: dict[str, Any] = {}
    _install_fake_popen(monkeypatch, devin_review_resume, captured)
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())
    return SimpleNamespace(
        app=app,
        reviews_dir=reviews_dir,
        checkout=checkout,
        log_path=log_path,
        captured=captured,
    )


def _drive_site(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_host: Any,
    site: str,
    mode: str,
    events: list[Any],
    *,
    watcher: bool = True,
    configure_tail: Any = None,
    resume_session_id: str | None = "sess-1",
) -> SimpleNamespace:
    fake_host(clock=FakeClock(start=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)))
    monkeypatch.setattr(uuid, "uuid4", lambda: FIXED_UUID)
    if mode == "resume":
        rig = _resume_rig(monkeypatch, tmp_path, seed_session_id=resume_session_id)
        control = _install_tail(monkeypatch, site, events, watcher=watcher)
        if configure_tail is not None:
            configure_tail(control)
        try:
            worker = SimpleNamespace(adapter_kind="devin", log_path=str(rig.log_path))
            result = devin_review_resume.resume_exec_rejected_review(
                rig.app, worker, PR, rig.reviews_dir
            )
        finally:
            control.close()
        return SimpleNamespace(
            result=result,
            tail=control,
            reviews_dir=rig.reviews_dir,
            checkout=rig.checkout,
            log_path=rig.log_path,
            captured=rig.captured,
        )

    arrangement = _launch_arrangement(monkeypatch, tmp_path, site, mode, events)
    control = _install_tail(monkeypatch, site, events, watcher=watcher)
    if configure_tail is not None:
        configure_tail(control)
    try:
        result = _invoke_launch(arrangement, site, mode)
    finally:
        control.close()
    return SimpleNamespace(
        result=result,
        tail=control,
        sessions_dir=arrangement.sessions_dir,
        worktree_path=arrangement.worktree_path,
        prompt_path=arrangement.prompt_path,
        captured=arrangement.captured,
    )


def _launch_rows() -> list[Any]:
    return [
        pytest.param("claude-code", "worker", id="claude-code-worker"),
        pytest.param("api", "worker", id="api-worker"),
        pytest.param("opencode", "worker", id="opencode-worker"),
        pytest.param("devin-shell", "worker", id="devin-shell-worker"),
        pytest.param("claude-code", "reviewer", id="claude-code-reviewer"),
        pytest.param("devin-shell", "reviewer", id="devin-shell-reviewer"),
        pytest.param("review-resume", "resume", id="review-resume"),
    ]


def _worker_rows() -> list[Any]:
    return [
        pytest.param("claude-code", "worker", id="claude-code-worker"),
        pytest.param("api", "worker", id="api-worker"),
        pytest.param("opencode", "worker", id="opencode-worker"),
        pytest.param("devin-shell", "worker", id="devin-shell-worker"),
        pytest.param("review-resume", "resume", id="review-resume"),
    ]


@pytest.mark.parametrize(("site", "mode"), _launch_rows())
def test_tail_runs_in_one_order(monkeypatch, tmp_path, fake_host, caplog, site, mode) -> None:
    events: list[Any] = []
    with caplog.at_level(logging.INFO):
        outcome = _drive_site(monkeypatch, tmp_path, fake_host, site, mode, events)

    if mode == "resume":
        assert outcome.result is True
    else:
        assert outcome.result.error is None and outcome.result.pid == PID
    expected = ["start_time", "watcher", "marker", "sidecar"]
    if mode != "resume":
        expected.insert(3, "info")
    assert _event_names(events) == expected
    if mode == "resume":
        launch_lines = [
            record for record in caplog.records if record.getMessage().startswith("worker launch:")
        ]
        assert launch_lines == []


@pytest.mark.parametrize(("site", "mode"), _launch_rows())
def test_watcher_gets_outcome_worktree_only_for_a_worker(
    monkeypatch, tmp_path, fake_host, site, mode
) -> None:
    events: list[Any] = []
    outcome = _drive_site(monkeypatch, tmp_path, fake_host, site, mode, events)

    watcher_events = [
        event for event in events if isinstance(event, tuple) and event[0] == "watcher"
    ]
    assert len(watcher_events) == 1
    expected = outcome.worktree_path if mode == "worker" else None
    assert watcher_events[0][1] == expected


@pytest.mark.parametrize(("site", "mode"), _worker_rows())
def test_terminal_record_lands_under_the_site_suffix(
    monkeypatch, tmp_path, fake_host, site, mode
) -> None:
    events: list[Any] = []
    outcome = _drive_site(monkeypatch, tmp_path, fake_host, site, mode, events, watcher=False)
    directory = outcome.reviews_dir if mode == "resume" else outcome.sessions_dir
    if mode == "resume":
        expected = directory / "issue-2087.devin.terminal.json"
    elif site == "devin-shell":
        expected = directory / "issue-41.devin.terminal.json"
    else:
        expected = directory / f"issue-41.{_SUFFIXES[site]}.terminal.json"

    deadline = time.monotonic() + 5.0
    matches: list[Path] = []
    while time.monotonic() < deadline:
        matches = list(directory.glob("*.terminal.json"))
        if matches == [expected]:
            break
        time.sleep(0.02)
    assert matches == [expected]


@pytest.mark.parametrize(("site", "mode"), _worker_rows())
def test_marker_oserror_is_swallowed(monkeypatch, tmp_path, fake_host, site, mode) -> None:
    def configure(control: _TailControl) -> None:
        control.marker_error = OSError("marker denied")

    events: list[Any] = []
    outcome = _drive_site(
        monkeypatch, tmp_path, fake_host, site, mode, events, configure_tail=configure
    )

    if mode == "resume":
        assert outcome.result is True
        payload = json.loads((outcome.reviews_dir / "issue-2087.json").read_text(encoding="utf-8"))
    else:
        assert outcome.result.error is None
        assert outcome.result.pid == PID
        sidecar_name = (
            "issue-41.json" if site == "devin-shell" else f"issue-41.{_SUFFIXES[site]}.json"
        )
        payload = json.loads((outcome.sessions_dir / sidecar_name).read_text(encoding="utf-8"))
    assert payload["pid"] == PID


def _expected_record(
    *,
    issue_number: int,
    branch: str,
    worktree_path: str,
    prompt_path: str,
    command: list[str],
    log_path: str,
    session_id: str | None,
    xdist_cap: str | None,
    uv_no_sync: str | None,
) -> dict[str, Any]:
    return {
        "issue_number": issue_number,
        "branch": branch,
        "worktree_path": worktree_path,
        "prompt_path": prompt_path,
        "command": command,
        "pid": PID,
        "started_at": STARTED_AT,
        "log_path": log_path,
        "error": None,
        "failure_kind": None,
        "process_start_time": START_TIME,
        "reclaimed": None,
        "last_activity_at": None,
        "log_bytes": None,
        "attempt_ref": None,
        "attempt_ahead_of_main": None,
        "rate_limit_defer_until": None,
        "inconclusive_probe_deferred_count": 0,
        "session_id": session_id,
        "xdist_cap": xdist_cap,
        "uv_no_sync": uv_no_sync,
    }


def _expected_claude_sidecar(outcome: SimpleNamespace, site: str) -> dict[str, Any]:
    expected = _expected_record(
        issue_number=ISSUE,
        branch=BRANCH,
        worktree_path=str(outcome.worktree_path),
        prompt_path=str(outcome.worktree_path / ".orchestrator-prompt.md"),
        command=list(outcome.result.command),
        log_path=str(outcome.sessions_dir / "issue-41.claude.log"),
        session_id=str(FIXED_UUID),
        xdist_cap="2",
        uv_no_sync="1",
    )
    return expected | {
        "adapter_kind": site,
        "provider": "",
        "tool_released_at": None,
    }


def _expected_devin_sidecar(outcome: SimpleNamespace) -> dict[str, Any]:
    return _expected_record(
        issue_number=ISSUE,
        branch=BRANCH,
        worktree_path=str(outcome.worktree_path),
        prompt_path=str(outcome.prompt_path),
        command=list(outcome.result.command),
        log_path=str(outcome.sessions_dir / "issue-41.log"),
        session_id=str(FIXED_UUID),
        xdist_cap="2",
        uv_no_sync="1",
    )


def _expected_resume_sidecar(outcome: SimpleNamespace) -> dict[str, Any]:
    return _expected_record(
        issue_number=PR,
        branch="agent/issue-2081-x",
        worktree_path=str(outcome.checkout),
        prompt_path=str(outcome.reviews_dir / "p.md"),
        command=outcome.captured["argv"],
        log_path=str(outcome.log_path),
        session_id="sess-1",
        xdist_cap=None,
        uv_no_sync=None,
    )


def _json_write_bytes(expected: dict[str, Any]) -> bytes:
    # write_json_atomic uses text mode; Windows therefore persists CRLF bytes.
    raw = (json.dumps(expected, indent=2, sort_keys=True) + "\n").encode()
    return raw.replace(b"\n", b"\r\n") if os.name == "nt" else raw


@pytest.mark.parametrize(
    ("site", "mode"),
    [
        pytest.param("claude-code", "worker", id="claude-code-worker"),
        pytest.param("api", "worker", id="api-worker"),
        pytest.param("opencode", "worker", id="opencode-worker"),
        pytest.param("devin-shell", "worker", id="devin-shell-worker"),
        pytest.param("review-resume", "resume", id="review-resume-sess-1"),
    ],
)
def test_sidecar_bytes(monkeypatch, tmp_path, fake_host, site, mode) -> None:
    events: list[Any] = []
    outcome = _drive_site(monkeypatch, tmp_path, fake_host, site, mode, events)

    if mode == "resume":
        path = outcome.reviews_dir / "issue-2087.json"
        expected = _expected_resume_sidecar(outcome)
    elif site == "devin-shell":
        path = outcome.sessions_dir / "issue-41.json"
        expected = _expected_devin_sidecar(outcome)
    else:
        path = outcome.sessions_dir / f"issue-41.{_SUFFIXES[site]}.json"
        expected = _expected_claude_sidecar(outcome, site)
    assert path.read_bytes() == _json_write_bytes(expected)


@pytest.mark.parametrize(
    "site",
    ["claude-code", "api", "opencode", "devin-shell"],
    ids=["claude-code-worker", "api-worker", "opencode-worker", "devin-shell-worker"],
)
def test_info_line_text_and_logger(monkeypatch, tmp_path, fake_host, site) -> None:
    events: list[Any] = []
    outcome = _drive_site(monkeypatch, tmp_path, fake_host, site, "worker", events)

    records = outcome.tail.info_records
    assert len(records) == 1
    expected_logger = (
        "charlie_work.claude_code" if site in _CLAUDE_KINDS else "charlie_work.devin_shell"
    )
    assert records[0].name == expected_logger
    label = site if site in _CLAUDE_KINDS else "devin-shell"
    expected_prefix = (
        f"worker launch: adapter={label} issue=41 worktree={outcome.worktree_path} "
        f"pid=4242 session_id={FIXED_UUID} xdist_cap=2(config) uv_no_sync=1(config) at="
    )
    assert records[0].getMessage().startswith(expected_prefix)


@pytest.mark.parametrize(
    ("seed_session_id", "marker_session_id", "sidecar_session_id"),
    [
        pytest.param("sess-1", "sess-1", "sess-1", id="sess-1"),
        pytest.param(None, str(FIXED_UUID), None, id="absent"),
    ],
)
def test_resume_keeps_or_mints_the_session_id(
    monkeypatch, tmp_path, fake_host, seed_session_id, marker_session_id, sidecar_session_id
) -> None:
    events: list[Any] = []
    outcome = _drive_site(
        monkeypatch,
        tmp_path,
        fake_host,
        "review-resume",
        "resume",
        events,
        resume_session_id=seed_session_id,
    )

    marker_events = [
        event for event in events if isinstance(event, tuple) and event[0] == "marker"
    ]
    assert marker_events == [("marker", marker_session_id)]
    payload = json.loads((outcome.reviews_dir / "issue-2087.json").read_text(encoding="utf-8"))
    assert payload["session_id"] == sidecar_session_id


@pytest.mark.parametrize(("site", "mode"), _worker_rows())
def test_watcher_start_failure_is_logged_and_launch_continues(
    monkeypatch, tmp_path, fake_host, caplog, site, mode
) -> None:
    def configure(control: _TailControl) -> None:
        control.watcher_error = RuntimeError("can't start new thread")

    events: list[Any] = []
    with caplog.at_level(logging.WARNING, logger="charlie_work.launch_post_spawn"):
        outcome = _drive_site(
            monkeypatch, tmp_path, fake_host, site, mode, events, configure_tail=configure
        )

    expected = ["start_time", "watcher", "marker", "sidecar"]
    if mode != "resume":
        expected.insert(3, "info")
    assert _event_names(events) == expected
    if mode == "resume":
        assert outcome.result is True
    else:
        assert outcome.result.error is None
        assert outcome.result.pid == PID
    names = _event_names(events)
    assert "kill" not in names and "launch_failed" not in names
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "charlie_work.launch_post_spawn" and record.levelno == logging.WARNING
    ]
    assert any("can't start new thread" in message for message in warnings), warnings


@pytest.mark.parametrize(
    ("site", "mode"),
    [
        pytest.param("claude-code", "worker", id="claude-code-worker"),
        pytest.param("devin-shell", "worker", id="devin-shell-worker"),
        pytest.param("review-resume", "resume", id="review-resume"),
    ],
)
def test_sidecar_write_failure_kills_before_teardown(
    monkeypatch, tmp_path, fake_host, site, mode
) -> None:
    def configure(control: _TailControl) -> None:
        control.fail_success_sidecar = True

    events: list[Any] = []
    outcome = _drive_site(
        monkeypatch, tmp_path, fake_host, site, mode, events, configure_tail=configure
    )

    names = _event_names(events)
    tail = events[names.index("sidecar") :]
    if mode == "resume":
        assert outcome.result is False
        assert tail == [("sidecar", None), ("kill", PID), ("launch_failed", "internal")]
        return

    assert outcome.result.pid is None
    assert outcome.result.error.startswith("post-spawn Sidecar write failed: ")
    assert len(tail) == 5
    assert tail[:4] == [
        ("sidecar", None),
        ("kill", PID),
        ("remove", "remove_worktree"),
        ("launch_failed", "internal"),
    ]
    assert tail[4][0] == "sidecar"
    assert isinstance(tail[4][1], str)
    assert tail[4][1].startswith("post-spawn Sidecar write failed: ")


def test_devin_start_time_probe_raising_oserror(monkeypatch, tmp_path, fake_host) -> None:
    """A raising probe escapes, the approved behaviour matching ``launch_claude_worker``."""
    fake_host(clock=FakeClock(start=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)))
    monkeypatch.setattr(uuid, "uuid4", lambda: FIXED_UUID)
    events: list[Any] = []
    arrangement = _launch_arrangement(monkeypatch, tmp_path, "devin-shell", "worker", events)
    control = _install_tail(monkeypatch, "devin-shell", events)
    control.start_time_error = OSError("probe failed")
    popen_calls: list[list[str]] = []

    def counting_popen(command: Any, *args: Any, **kwargs: Any) -> _FakeProcess:
        popen_calls.append(list(command))
        return _FakeProcess()

    monkeypatch.setattr(devin_shell, "popen_worker", counting_popen)
    try:
        with pytest.raises(OSError, match="probe failed"):
            _invoke_launch(arrangement, "devin-shell", "worker")
    finally:
        control.close()

    assert len(popen_calls) == 1
    assert ("remove", "remove_worktree") not in events
    assert not any(isinstance(event, tuple) and event[0] == "launch_failed" for event in events)
    assert not (arrangement.sessions_dir / "issue-41.json").exists()


def test_record_for_fields_exist_on_both_record_types() -> None:
    required = {"command", "pid", "started_at", "process_start_time", "error", "session_id"}
    claude_fields = {field.name for field in dataclasses.fields(claude_code.ClaudeWorkerRecord)}
    devin_fields = {field.name for field in dataclasses.fields(devin_shell.SessionRecord)}
    assert required <= claude_fields
    assert required <= devin_fields
