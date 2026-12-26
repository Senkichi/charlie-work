from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from _worker_fixtures import _wg
from _worktree_fixtures import _init_bare_remote_and_clone, _setup_completed_worktree
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import (
    AutoMergeConfig,
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.devin_shell import (
    SessionRecord,
    _sidecar_path as devin_sidecar_path,
)
from charlie_work.worker import WorkerView, iter_workers


def test_iter_workers_empty_dir(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    workers = iter_workers(sessions_dir)
    assert workers == []


def test_iter_workers_mixed_adapters(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    devin_sidecar = sessions_dir / "issue-1.json"
    devin_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 1,
                "branch": "agent/issue-1",
                "worktree_path": "/tmp/worktree-1",
                "prompt_path": "/tmp/prompt-1.md",
                "command": ["devin", "prompt.md"],
                "pid": 12345,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-1.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    claude_sidecar = sessions_dir / "issue-2.claude.json"
    claude_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 2,
                "branch": "agent/issue-2",
                "worktree_path": "/tmp/worktree-2",
                "prompt_path": "/tmp/prompt-2.md",
                "command": ["claude", "prompt.md"],
                "pid": 67890,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-2.claude.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    workers = iter_workers(sessions_dir)
    assert len(workers) == 2

    devin_worker = next(w for w in workers if w.adapter_kind == "devin")
    assert devin_worker.issue_number == 1
    assert devin_worker.pid == 12345
    assert devin_worker.adapter_kind == "devin"

    claude_worker = next(w for w in workers if w.adapter_kind == "claude-code")
    assert claude_worker.issue_number == 2
    assert claude_worker.pid == 67890
    assert claude_worker.adapter_kind == "claude-code"


def test_iter_workers_skips_malformed_sidecar(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    devin_sidecar = sessions_dir / "issue-1.json"
    devin_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 1,
                "branch": "agent/issue-1",
                "worktree_path": "/tmp/worktree-1",
                "prompt_path": "/tmp/prompt-1.md",
                "command": ["devin", "prompt.md"],
                "pid": 12345,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-1.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    malformed_sidecar = sessions_dir / "issue-2.json"
    malformed_sidecar.write_text("{ invalid json", encoding="utf-8")

    claude_sidecar = sessions_dir / "issue-3.claude.json"
    claude_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 3,
                "branch": "agent/issue-3",
                "worktree_path": "/tmp/worktree-3",
                "prompt_path": "/tmp/prompt-3.md",
                "command": ["claude", "prompt.md"],
                "pid": 67890,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-3.claude.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    workers = iter_workers(sessions_dir)
    assert len(workers) == 2
    assert all(w.issue_number in (1, 3) for w in workers)


def test_worker_view_is_alive_devin(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path="/tmp/issue-1.log",
        worktree_path="/tmp/worktree-1",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    assert worker.is_alive() is True

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    assert worker.is_alive() is False


def test_worker_view_is_alive_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = WorkerView(
        adapter_kind="claude-code",
        issue_number=2,
        repo_key="",
        pid=67890,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path="/tmp/issue-2.claude.log",
        worktree_path="/tmp/worktree-2",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    assert worker.is_alive() is True

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    assert worker.is_alive() is False


def test_worker_view_is_alive_unknown_adapter() -> None:
    worker = WorkerView(
        adapter_kind="unknown-adapter",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path="/tmp/issue-1.log",
        worktree_path="/tmp/worktree-1",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )
    assert worker.is_alive() is False


def test_worker_view_log_stat(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    log_file = sessions_dir / "issue-1.log"
    log_file.write_text("test log content", encoding="utf-8")

    worker = WorkerView(
        adapter_kind="devin",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path=str(log_file),
        worktree_path="/tmp/worktree-1",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    stat_result = worker.log_stat()
    assert stat_result is not None
    assert stat_result.st_size > 0

    worker_missing_log = WorkerView(
        adapter_kind="devin",
        issue_number=2,
        repo_key="",
        pid=67890,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path=str(sessions_dir / "issue-2.log"),
        worktree_path="/tmp/worktree-2",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    assert worker_missing_log.log_stat() is None


def test_claude_worker_record_from_dict_roundtrip() -> None:
    original = ClaudeWorkerRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/worktree-1",
        prompt_path="/tmp/prompt-1.md",
        command=("claude", "prompt.md"),
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        log_path="/tmp/issue-1.claude.log",
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
        last_activity_at="2026-07-06T01:00:00Z",
        log_bytes=1024,
    )

    payload = original.to_dict()
    reconstructed = ClaudeWorkerRecord.from_dict(payload)
    assert reconstructed == original


def test_claude_worker_record_from_dict_missing_optional_fields() -> None:
    payload = {
        "issue_number": 1,
        "branch": "agent/issue-1",
        "worktree_path": "/tmp/worktree-1",
        "prompt_path": "/tmp/prompt-1.md",
        "command": ["claude", "prompt.md"],
        "pid": 12345,
        "started_at": "2026-07-06T00:00:00Z",
        "log_path": "/tmp/issue-1.claude.log",
    }

    record = ClaudeWorkerRecord.from_dict(payload)
    assert record.issue_number == 1
    assert record.error is None
    assert record.failure_kind is None
    assert record.process_start_time is None
    assert record.reclaimed is None
    assert record.last_activity_at is None
    assert record.log_bytes is None


def test_claude_worker_record_log_stat_fields_roundtrip() -> None:
    original = ClaudeWorkerRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/worktree-1",
        prompt_path="/tmp/prompt-1.md",
        command=("claude", "prompt.md"),
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        log_path="/tmp/issue-1.claude.log",
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
        last_activity_at="2026-07-06T01:30:45Z",
        log_bytes=2048,
    )

    payload = original.to_dict()
    assert "last_activity_at" in payload
    assert "log_bytes" in payload
    assert payload["last_activity_at"] == "2026-07-06T01:30:45Z"
    assert payload["log_bytes"] == 2048

    reconstructed = ClaudeWorkerRecord.from_dict(payload)
    assert reconstructed.last_activity_at == "2026-07-06T01:30:45Z"
    assert reconstructed.log_bytes == 2048


def test_session_record_started_at_canonical_at_construction() -> None:
    record = SessionRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/worktree-1",
        prompt_path="/tmp/prompt-1.md",
        command=("devin",),
        pid=12345,
        started_at="2026-07-13T16:04:45.267596+00:00",
        log_path="/tmp/issue-1.log",
    )
    assert record.started_at == "2026-07-13T16:04:45Z"


def test_claude_worker_record_started_at_canonical_at_construction() -> None:
    record = ClaudeWorkerRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/worktree-1",
        prompt_path="/tmp/prompt-1.md",
        command=("claude",),
        pid=12345,
        started_at="2026-07-13T16:04:45.267596+00:00",
        log_path="/tmp/issue-1.claude.log",
    )
    assert record.started_at == "2026-07-13T16:04:45Z"


def test_session_record_from_dict_rejects_missing_started_at() -> None:
    payload = {
        "issue_number": 203,
        "generated_at": "2026-07-13T19:52:10.811933+00:00",
        "matched": False,
        "db_path": "C:/fake/sessions.db",
    }
    with pytest.raises(ValueError, match="started_at"):
        SessionRecord.from_dict(payload)


def test_claude_worker_record_from_dict_rejects_missing_started_at() -> None:
    payload = {
        "issue_number": 203,
        "generated_at": "2026-07-13T19:52:10.811933+00:00",
        "matched": False,
    }
    with pytest.raises(ValueError, match="started_at"):
        ClaudeWorkerRecord.from_dict(payload)


def test_session_record_from_dict_derives_started_at_from_process_start_time() -> None:
    payload = {
        "issue_number": 1,
        "branch": "agent/issue-1",
        "worktree_path": "/tmp/worktree-1",
        "prompt_path": "/tmp/prompt-1.md",
        "command": ["devin", "prompt.md"],
        "pid": 12345,
        "started_at": "",
        "log_path": "/tmp/issue-1.log",
        "process_start_time": 1710000000.0,
    }
    record = SessionRecord.from_dict(payload)
    assert record.started_at == "2024-03-09T16:00:00Z"


def test_claude_worker_record_from_dict_derives_started_at_from_process_start_time() -> None:
    payload = {
        "issue_number": 1,
        "branch": "agent/issue-1",
        "worktree_path": "/tmp/worktree-1",
        "prompt_path": "/tmp/prompt-1.md",
        "command": ["claude", "prompt.md"],
        "pid": 12345,
        "started_at": "",
        "log_path": "/tmp/issue-1.claude.log",
        "process_start_time": 1710000000.0,
    }
    record = ClaudeWorkerRecord.from_dict(payload)
    assert record.started_at == "2024-03-09T16:00:00Z"


def test_canonical_started_at_normalizes_non_utc_offsets_to_utc() -> None:
    from charlie_work.state import _canonical_started_at

    assert _canonical_started_at("2026-07-13T16:04:45+02:00") == "2026-07-13T14:04:45Z"
    assert _canonical_started_at("2026-07-13T16:04:45.267596+02:00") == "2026-07-13T14:04:45Z"
    assert _canonical_started_at("2026-07-13T16:04:45-07:00") == "2026-07-13T23:04:45Z"


def test_worker_view_reap_sidecar_devin(tmp_path: Path) -> None:
    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    issue_number = 1
    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 1,
                "branch": "agent/issue-1",
                "worktree_path": "/tmp/worktree-1",
                "prompt_path": "/tmp/prompt-1.md",
                "command": ["devin", "prompt.md"],
                "pid": 12345,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-1.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    assert sidecar_path.exists()

    worker = WorkerView(
        adapter_kind="devin",
        issue_number=issue_number,
        repo_key="",
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path=str(sessions_dir / "issue-1.log"),
        worktree_path="/tmp/worktree-1",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    worker.reap_sidecar(sessions_dir)

    assert not sidecar_path.exists()


def test_devin_sidecars_never_populate_claude_progress_fields(tmp_path: Path) -> None:
    from charlie_work.devin_shell import SessionRecord

    devin_record = SessionRecord(
        issue_number=1,
        branch="agent/issue-1",
        worktree_path="/tmp/worktree-1",
        prompt_path="/tmp/prompt-1.md",
        command=("devin", "prompt.md"),
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        log_path="/tmp/issue-1.log",
        error=None,
        failure_kind=None,
        process_start_time=1710000000.0,
        reclaimed=None,
        last_activity_at="2026-07-06T01:30:45Z",
        log_bytes=2048,
    )

    assert not hasattr(devin_record, "tool_call_count")
    assert not hasattr(devin_record, "turn_count")
    assert not hasattr(devin_record, "tokens")
    assert not hasattr(devin_record, "cost_usd")

    payload = devin_record.to_dict()
    assert "tool_call_count" not in payload
    assert "turn_count" not in payload
    assert "tokens" not in payload
    assert "cost_usd" not in payload

    reconstructed = SessionRecord.from_dict(payload)
    assert not hasattr(reconstructed, "tool_call_count")
    assert not hasattr(reconstructed, "turn_count")
    assert not hasattr(reconstructed, "tokens")
    assert not hasattr(reconstructed, "cost_usd")


def test_worker_view_reap_sidecar_claude(tmp_path: Path) -> None:
    from charlie_work.claude_code import _sidecar_path as claude_sidecar_path

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    issue_number = 2
    sidecar_path = claude_sidecar_path(sessions_dir, issue_number)
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 2,
                "branch": "agent/issue-2",
                "worktree_path": "/tmp/worktree-2",
                "prompt_path": "/tmp/prompt-2.md",
                "command": ["claude", "prompt.md"],
                "pid": 67890,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-2.claude.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    assert sidecar_path.exists()

    worker = WorkerView(
        adapter_kind="claude-code",
        issue_number=issue_number,
        repo_key="",
        pid=67890,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path=str(sessions_dir / "issue-2.claude.log"),
        worktree_path="/tmp/worktree-2",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    worker.reap_sidecar(sessions_dir)

    assert not sidecar_path.exists()


def test_worker_view_reap_sidecar_unknown_adapter(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    worker = WorkerView(
        adapter_kind="unknown-adapter",
        issue_number=1,
        repo_key="",
        pid=12345,
        started_at="2026-07-06T00:00:00Z",
        process_start_time=1710000000.0,
        log_path="/tmp/issue-1.log",
        worktree_path="/tmp/worktree-1",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    worker.reap_sidecar(sessions_dir)


def test_worker_view_is_alive_api(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = WorkerView(
        adapter_kind="api",
        issue_number=3,
        repo_key="",
        pid=54321,
        started_at="2026-07-22T00:00:00Z",
        process_start_time=1710000000.0,
        log_path="/tmp/issue-3.claude.log",
        worktree_path="/tmp/worktree-3",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)
    assert worker.is_alive() is True

    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)
    assert worker.is_alive() is False


def test_worker_view_reap_sidecar_api(tmp_path: Path) -> None:
    from charlie_work.claude_code import _sidecar_path as claude_sidecar_path

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    issue_number = 3
    sidecar_path = claude_sidecar_path(sessions_dir, issue_number, "api")
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 3,
                "branch": "agent/issue-3",
                "worktree_path": "/tmp/worktree-3",
                "prompt_path": "/tmp/prompt-3.md",
                "command": ["claude"],
                "pid": 54321,
                "started_at": "2026-07-22T00:00:00Z",
                "log_path": str(sessions_dir / "issue-3.claude.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
                "adapter_kind": "api",
                "provider": "kimi-k3",
            }
        ),
        encoding="utf-8",
    )

    assert sidecar_path.exists()

    worker = WorkerView(
        adapter_kind="api",
        issue_number=issue_number,
        repo_key="",
        pid=54321,
        started_at="2026-07-22T00:00:00Z",
        process_start_time=1710000000.0,
        log_path=str(sessions_dir / "issue-3.claude.log"),
        worktree_path="/tmp/worktree-3",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    worker.reap_sidecar(sessions_dir)

    assert not sidecar_path.exists()


def test_iter_workers_surfaces_api_sidecars(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    api_sidecar = sessions_dir / "issue-4.api.json"
    api_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 4,
                "branch": "agent/issue-4",
                "worktree_path": "/tmp/worktree-4",
                "prompt_path": "/tmp/prompt-4.md",
                "command": ["claude"],
                "pid": 44444,
                "started_at": "2026-07-22T00:00:00Z",
                "log_path": str(sessions_dir / "issue-4.claude.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
                "adapter_kind": "api",
                "provider": "kimi-k3",
            }
        ),
        encoding="utf-8",
    )

    workers = iter_workers(sessions_dir)
    api_workers = [w for w in workers if w.adapter_kind == "api"]
    assert len(api_workers) == 1
    assert api_workers[0].issue_number == 4
    assert api_workers[0].adapter_kind == "api"


def test_update_worker_log_stat_api_writes_api_sidecar(tmp_path: Path) -> None:
    from charlie_work.claude_code import _sidecar_path as claude_sidecar_path
    from charlie_work.worker import update_worker_log_stat

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    issue_number = 5
    log_path = sessions_dir / "issue-5.claude.log"
    log_path.write_text("log content\n", encoding="utf-8")

    sidecar_path = claude_sidecar_path(sessions_dir, issue_number, "api")
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 5,
                "branch": "agent/issue-5",
                "worktree_path": "/tmp/worktree-5",
                "prompt_path": "/tmp/prompt-5.md",
                "command": ["claude"],
                "pid": 55555,
                "started_at": "2026-07-22T00:00:00Z",
                "log_path": str(log_path),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
                "adapter_kind": "api",
                "provider": "kimi-k3",
                "last_activity_at": None,
                "log_bytes": None,
            }
        ),
        encoding="utf-8",
    )

    worker = WorkerView(
        adapter_kind="api",
        issue_number=issue_number,
        repo_key="",
        pid=55555,
        started_at="2026-07-22T00:00:00Z",
        process_start_time=1710000000.0,
        log_path=str(log_path),
        worktree_path="/tmp/worktree-5",
        error=None,
        failure_kind=None,
        reclaimed=None,
    )

    update_worker_log_stat(sessions_dir, worker)

    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["last_activity_at"] is not None
    assert payload["log_bytes"] is not None
    assert not (sessions_dir / "issue-5.claude.json").exists()


def test_workflow_classify_dead_sessions_reaps_sidecar(tmp_path: Path) -> None:
    from charlie_work.config import (
        AutoMergeConfig,
        DevinConfig,
        OrchestratorConfig,
        WatchdogConfig,
        WorkerRoleConfig,
    )
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state
    from datetime import UTC, datetime
    import sys

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=0),
        worker=WorkerRoleConfig(harness="command"),
    )

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("Session log\n", encoding="utf-8")

    issue_number = 123
    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    record = SessionRecord(
        issue_number=issue_number,
        branch="agent/issue-123",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    assert sidecar_path.exists()

    class FakeGitHub:
        def __init__(self) -> None:
            self.issues = [
                {
                    "number": issue_number,
                    "title": "Test issue",
                    "url": "https://example.test/issues/123",
                    "body": "Test",
                    "labels": [{"name": config.labels.ready}],
                }
            ]
            self.prs = []
            self.labels_added = []
            self.labels_removed = []

        def issue_list(self, labels=None, state=None):
            return self.issues

        def issue_view(self, number: int):
            for issue in self.issues:
                if issue["number"] == number:
                    return issue
            raise ValueError(f"Issue {number} not found")

        def pr_list(self):
            return self.prs

        def add_issue_label(self, number: int, label: str) -> bool:
            self.labels_added.append((number, label))
            return True

        def remove_issue_label(self, number: int, label: str) -> bool:
            self.labels_removed.append((number, label))
            return True

    fake_gh = FakeGitHub()

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, fake_gh, config, write_gate=_wg(state_file)
    )

    assert not sidecar_path.exists(), "Sidecar should be reaped after dead session classification"


def test_workflow_classify_dead_sessions_reaps_probe_error_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state
    from charlie_work.post_mortem import ActivitySource, RealActivityProbe
    import sys

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=1),
        worker=WorkerRoleConfig(harness="command"),
    )

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-123.log"
    log_path.write_text("Session log\n", encoding="utf-8")

    issue_number = 123
    sidecar_path = devin_sidecar_path(sessions_dir, issue_number)
    record = SessionRecord(
        issue_number=issue_number,
        branch="agent/issue-123",
        worktree_path="/tmp/worktree",
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=99999,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="probe_error",
        failure_kind="live_worker_redispatch_averted",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    class FakeGitHub:
        def __init__(self) -> None:
            self.issues = [
                {
                    "number": issue_number,
                    "title": "Test issue",
                    "url": "https://example.test/issues/123",
                    "body": "Test",
                    "labels": [{"name": config.labels.in_progress}],
                }
            ]
            self.prs = []
            self.labels_added = []
            self.labels_removed = []

        def issue_list(self, labels=None, state=None):
            return self.issues

        def issue_view(self, number: int):
            for issue in self.issues:
                if issue["number"] == number:
                    return issue
            raise ValueError(f"Issue {number} not found")

        def pr_list(self):
            return self.prs

        def add_issue_label(self, number: int, label: str) -> bool:
            self.labels_added.append((number, label))
            return True

        def remove_issue_label(self, number: int, label: str) -> bool:
            self.labels_removed.append((number, label))
            return True

    fake_gh = FakeGitHub()

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")

    def _inconclusive_probe(*_args: object, **_kwargs: object) -> RealActivityProbe:
        return RealActivityProbe(
            sources=(
                ActivitySource(
                    name="sessions.db",
                    timestamp=None,
                    staleness_seconds=None,
                    error="no session found matching working_directory",
                ),
                ActivitySource(
                    name="devin_per_pid_log",
                    timestamp=None,
                    staleness_seconds=None,
                    error="no per-PID log found",
                ),
            )
        )

    monkeypatch.setattr("charlie_work.worker.real_activity_probe_for", _inconclusive_probe)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, fake_gh, config, write_gate=_wg(state_file)
    )
    assert sidecar_path.exists()
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar.get("inconclusive_probe_deferred_count") == 1
    assert fake_gh.labels_removed == []
    assert fake_gh.labels_added == []

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, fake_gh, config, write_gate=_wg(state_file)
    )
    assert not sidecar_path.exists()
    assert (123, config.labels.in_progress) in fake_gh.labels_removed
    assert (123, config.labels.ready) in fake_gh.labels_added


_WF_ADAPTER_SIDECAR_SUFFIX = {"devin": "", "claude-code": ".claude", "api": ".api"}


def _wf_write_dead_session_sidecar(
    sessions_dir: Path,
    issue_number: int,
    branch: str,
    worktree_path: Path,
    adapter_kind: str,
    log_text: str,
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / f"issue-{issue_number}.log"
    log_path.write_text(log_text, encoding="utf-8")
    suffix = _WF_ADAPTER_SIDECAR_SUFFIX[adapter_kind]
    sidecar_path = sessions_dir / f"issue-{issue_number}{suffix}.json"
    if adapter_kind == "devin":
        record = SessionRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree_path),
            prompt_path="/tmp/prompt.md",
            command=("devin", "--prompt-file", "/tmp/prompt.md"),
            pid=None,
            started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            log_path=str(log_path),
            error=None,
        )
        sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    else:
        sidecar_path.write_text(
            json.dumps(
                {
                    "issue_number": issue_number,
                    "branch": branch,
                    "worktree_path": str(worktree_path),
                    "prompt_path": "/tmp/prompt.md",
                    "command": ["claude", "-p"],
                    "pid": None,
                    "started_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    "log_path": str(log_path),
                    "error": None,
                    "adapter_kind": adapter_kind,
                }
            ),
            encoding="utf-8",
        )
    return sidecar_path


class _NoOpGitHub:
    def __init__(self, issue_number: int, label: str) -> None:
        self._issue = {
            "number": issue_number,
            "title": f"issue {issue_number}",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": label}],
            "state": "OPEN",
        }
        self.labels_added: list[tuple[int, str]] = []
        self.labels_removed: list[tuple[int, str]] = []

    def pr_list(self) -> list[dict]:
        return []

    def issue_view(self, number: int):
        if number != self._issue["number"]:
            raise ValueError(f"issue {number} not found")
        return self._issue

    def add_issue_label(self, number: int, label: str) -> bool:
        self.labels_added.append((number, label))
        return True

    def remove_issue_label(self, number: int, label: str) -> bool:
        self.labels_removed.append((number, label))
        return True


@pytest.mark.parametrize("adapter_kind", ["devin", "claude-code", "api"])
def test_workflow_classify_dead_sessions_completed_skips_log_tail_throttle(
    tmp_path: Path, adapter_kind: str
) -> None:
    import sys

    from charlie_work.state import load_state
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit")
        ),
        devin=DevinConfig(dispatch_command=(sys.executable, "-c", "import sys; print('ok')")),
        watchdog=WatchdogConfig(max_inconclusive_probe_deferrals=0),
        worker=WorkerRoleConfig(harness="command"),
    )

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    issue_number = 656
    worktree_path, branch = _setup_completed_worktree(repo_root, issue_number)

    sessions_dir = repo_root / ".var" / "charlie-work" / "dispatches" / "sessions"
    sidecar_path = _wf_write_dead_session_sidecar(
        sessions_dir,
        issue_number,
        branch,
        worktree_path,
        adapter_kind,
        log_text=(
            '## Summary\n\nFixed generic substrings ("rate limit", "usage limit") '
            "that legitimately appear in this codebase's rate-limit/quota domain.\n"
        ),
    )

    gh = _NoOpGitHub(issue_number, config.labels.ready)

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")

    reaped = _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    assert len(reaped) == 1
    assert reaped[0]["adapter_kind"] == adapter_kind
    assert reaped[0]["failure_kind"] == "unpublished_work", (
        f"completed {adapter_kind} session was reclassified from log tail "
        f"(issue #656 regression): {reaped[0]['failure_kind']}"
    )
    assert not sidecar_path.exists()

    final_state = load_state(state_file)
    assert final_state.get("throttled_until") is None, (
        f"completed {adapter_kind} session set a fleet-wide throttle despite "
        f"session_completed=True (issue #656 regression): "
        f"{final_state.get('throttled_until')}"
    )


def test_iter_workers_backward_compatibility(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    devin_sidecar = sessions_dir / "issue-1.json"
    devin_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 1,
                "branch": "agent/issue-1",
                "worktree_path": "/tmp/worktree-1",
                "prompt_path": "/tmp/prompt-1.md",
                "command": ["devin", "prompt.md"],
                "pid": 12345,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-1.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    claude_sidecar = sessions_dir / "issue-2.claude.json"
    claude_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 2,
                "branch": "agent/issue-2",
                "worktree_path": "/tmp/worktree-2",
                "prompt_path": "/tmp/prompt-2.md",
                "command": ["claude", "prompt.md"],
                "pid": 67890,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-2.claude.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            }
        ),
        encoding="utf-8",
    )

    legacy_sidecar = sessions_dir / "issue-3.json"
    legacy_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 3,
                "branch": "agent/issue-3",
                "worktree_path": "/tmp/worktree-3",
                "prompt_path": "/tmp/prompt-3.md",
                "command": ["devin", "prompt.md"],
                "pid": 54321,
                "started_at": "2026-07-06T00:00:00Z",
                "log_path": str(sessions_dir / "issue-3.log"),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
            }
        ),
        encoding="utf-8",
    )

    workers = iter_workers(sessions_dir)
    assert len(workers) == 3

    devin_worker = next(w for w in workers if w.issue_number == 1)
    assert devin_worker.adapter_kind == "devin"
    assert devin_worker.reclaimed is None

    claude_worker = next(w for w in workers if w.issue_number == 2)
    assert claude_worker.adapter_kind == "claude-code"
    assert claude_worker.reclaimed is None

    legacy_worker = next(w for w in workers if w.issue_number == 3)
    assert legacy_worker.adapter_kind == "devin"
    assert legacy_worker.reclaimed is None
