"""A spawned Worker must end up recorded in a Sidecar or stopped, never running unseen.

A Sidecar write that fails after a successful spawn stops the Worker and returns
an error value with exactly one launch_failed; a Terminal record watcher that
fails to start is logged and the launch still succeeds.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _devin_shell_fixtures import _fake_worktree

from charlie_work.adapter_launch import checkout as launch_checkout
import charlie_work.process_utils as process_utils
from charlie_work import claude_code, devin_review_resume, devin_shell, launch_events
from charlie_work.atomic_write import write_json_atomic
from charlie_work.config import WRITER_MARKER_FILENAME

PID = 4242


class _LiveProcess:
    pid = PID
    returncode = 0

    def poll(self) -> int:
        return 0  # lets a real terminal-status watcher thread end at once

    def wait(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("a launch function must not block on the Worker")

    communicate = wait


def _locked_success_sidecar(path: Path, value: dict[str, Any]) -> None:
    """Fail only the success-record Sidecar write; error records are written for real."""
    if value.get("error") is None:
        raise PermissionError(5, "Access is denied", str(path))
    write_json_atomic(path, value)


def _thread_start_fails(*a: Any, **k: Any) -> Any:
    raise RuntimeError("can't start new thread")


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    calls = SimpleNamespace(killed=[], launch_failed=[], removed=[])
    monkeypatch.setattr(
        process_utils,
        "kill_process_tree",
        lambda pid, *a, **k: calls.killed.append(pid) or [pid],
    )
    monkeypatch.setattr(
        launch_events,
        "emit_launch_failed",
        lambda *a, **k: calls.launch_failed.append(k.get("error_class")),
    )
    return calls


def _launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapter: str, spy: SimpleNamespace
) -> tuple[Any, Path]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    module = claude_code if adapter == "claude-code" else devin_shell
    worktree = _fake_worktree(tmp_path, "agent/issue-41")
    monkeypatch.setattr(launch_checkout, "create_worktree", lambda *a, **k: worktree)
    monkeypatch.setattr(
        launch_checkout, "remove_worktree", lambda _r, path, **k: spy.removed.append(path) or True
    )
    monkeypatch.setattr(module, "popen_worker", lambda *a, **k: _LiveProcess())
    monkeypatch.setattr(module, "_get_process_start_time", lambda pid: 1.0)
    if adapter == "claude-code":
        record = claude_code.launch_claude_worker(
            41, "agent/issue-41", "prompt", repo_root=repo_root, sessions_dir=sessions_dir
        )
    else:
        prompt_path = tmp_path / "prompt.md"
        prompt_path.write_text("prompt", encoding="utf-8")
        record = devin_shell.launch_devin_session(
            41, "agent/issue-41", prompt_path, repo_root=repo_root, sessions_dir=sessions_dir
        )
    return record, worktree.path


@pytest.mark.parametrize("adapter", ["claude-code", "devin-shell"])
def test_sidecar_write_failure_after_spawn_stops_worker_and_returns_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spy: SimpleNamespace, adapter: str
) -> None:
    module = claude_code if adapter == "claude-code" else devin_shell
    write_attr = "_write_json_atomic" if adapter == "claude-code" else "_write_json"
    monkeypatch.setattr(module, write_attr, _locked_success_sidecar)

    record, worktree_path = _launch(monkeypatch, tmp_path, adapter, spy)

    assert record.error is not None and "Access is denied" in record.error
    assert record.pid is None
    assert spy.launch_failed == [launch_events.LAUNCH_ERR_INTERNAL]
    assert spy.killed == [PID], "the spawned Worker was left running"
    assert not (worktree_path / WRITER_MARKER_FILENAME).exists(), "Writer marker left behind"
    assert spy.removed == [worktree_path], "the Worker's checkout was not torn down"


@pytest.mark.parametrize("adapter", ["claude-code", "devin-shell"])
def test_watcher_start_failure_is_logged_and_launch_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    spy: SimpleNamespace,
    adapter: str,
) -> None:
    if adapter == "claude-code":
        monkeypatch.setattr(claude_code, "start_terminal_status_watcher", _thread_start_fails)
    else:
        monkeypatch.setattr(
            devin_shell, "maybe_start_terminal_status_watcher", _thread_start_fails
        )

    with caplog.at_level(logging.WARNING):
        record, worktree_path = _launch(monkeypatch, tmp_path, adapter, spy)

    assert record.error is None and record.pid == PID
    assert spy.killed == [] and spy.launch_failed == [] and spy.removed == []
    assert (worktree_path / WRITER_MARKER_FILENAME).exists()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("can't start new thread" in m for m in warnings), warnings


def _resume_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, Path, Path]:
    from _fakes_github import FakeGitHub

    from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
    from charlie_work.paths import runtime_paths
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
    (reviews_dir / "issue-2087.json").write_text(
        json.dumps(
            {
                "issue_number": 2087,
                "branch": "agent/issue-2081-x",
                "worktree_path": str(checkout),
                "prompt_path": str(reviews_dir / "p.md"),
                "command": ["devin", "--model", "swe-2-high", "--print"],
                "pid": 40001,
                "started_at": "2026-09-30T18:18:26Z",
                "log_path": str(log_path),
                "process_start_time": 1_790_792_306.5,
                "session_id": "sess-1",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        devin_review_resume,
        "run_captured",
        lambda *a, **k: SimpleNamespace(
            ok=True,
            stdout=json.dumps([{"id": "sess-1", "last_activity_at": 4_000_000_000}]),
            returncode=0,
        ),
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *a, **k: False)
    monkeypatch.setattr(devin_review_resume, "popen_worker", lambda *a, **k: _LiveProcess())
    monkeypatch.setattr(devin_review_resume, "_get_process_start_time", lambda pid: 1.0)
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())
    return app, reviews_dir, checkout


def test_review_resume_sidecar_write_failure_stops_reviewer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spy: SimpleNamespace
) -> None:
    app, reviews_dir, checkout = _resume_app(monkeypatch, tmp_path)
    monkeypatch.setattr(devin_review_resume, "_write_json", _locked_success_sidecar)
    monkeypatch.setattr(
        devin_review_resume, "maybe_start_terminal_status_watcher", lambda *a, **k: None
    )
    worker = SimpleNamespace(adapter_kind="devin", log_path=str(reviews_dir / "issue-2087.log"))

    resumed = devin_review_resume.resume_exec_rejected_review(app, worker, 2087, reviews_dir)

    assert resumed is False
    assert spy.launch_failed == [launch_events.LAUNCH_ERR_INTERNAL]
    assert spy.killed == [PID], "the resumed Reviewer was left running"
    assert not (checkout / WRITER_MARKER_FILENAME).exists(), "Writer marker left behind"


def test_review_resume_watcher_start_failure_is_logged_and_resume_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    spy: SimpleNamespace,
) -> None:
    app, reviews_dir, checkout = _resume_app(monkeypatch, tmp_path)
    monkeypatch.setattr(
        devin_review_resume, "maybe_start_terminal_status_watcher", _thread_start_fails
    )
    worker = SimpleNamespace(adapter_kind="devin", log_path=str(reviews_dir / "issue-2087.log"))

    with caplog.at_level(logging.WARNING):
        resumed = devin_review_resume.resume_exec_rejected_review(app, worker, 2087, reviews_dir)

    assert resumed is True
    assert spy.killed == [] and spy.launch_failed == []
    sidecar = json.loads((reviews_dir / "issue-2087.json").read_text(encoding="utf-8"))
    assert sidecar["pid"] == PID
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("can't start new thread" in m for m in warnings), warnings
