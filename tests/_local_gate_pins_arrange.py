"""Shared arrangement helpers for the local-merge-gate pin modules."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from charlie_work.atomic_write import write_json_atomic
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.local_gate_infra import LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
from charlie_work.local_lane import branch_head_sha
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (
    UNALLOCATABLE_PID,
    _gate_paths,
    _init_repo,
    _lane_app,
    _make_branch,
    _seed_approved,
)
from _local_gate_journal import GateJournal, install_gate_journal
from charlie_work.orchestration.local_merge_gate import (
    LOCAL_SUITE_GATE_MAX_ORPHANS,
    LOCAL_SUITE_GATE_MAX_RESYNCS,
)


class JournalProbe(FakeProcessProbe):
    """Liveness for the fake gate pid derived from the journal's launch/termination edges."""

    def __init__(self, alive: dict[int, float | None] | None = None) -> None:
        super().__init__(alive)
        self.journal: GateJournal | None = None

    def is_alive(self, pid: int | None, start_time: float | None = None) -> bool:
        self.calls.append((pid, start_time))
        if pid is None or pid <= 0:
            return False
        if pid == UNALLOCATABLE_PID:
            latest = None
            if self.journal is not None:
                for entry in self.journal.entries:
                    if entry.op == "launch":
                        latest = "launch"
                    elif entry.op in {"kill", "exit"} and entry.detail.get("pid") == pid:
                        latest = "terminated"
            return latest == "launch"
        if pid not in self._alive:
            return False
        actual = self._alive[pid]
        if start_time is None or actual is None:
            return True
        return actual == start_time


def _install_journal(
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
    *,
    alive: dict[int, float | None] | None = None,
) -> tuple[GateJournal, JournalProbe]:
    probe = JournalProbe(alive)
    journal = install_gate_journal(monkeypatch, fake_host, probe=probe)
    probe.journal = journal
    return journal, probe


def _new_lane(lane_repo: Path) -> tuple[OrchestratorApp, Path]:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    return _lane_app(lane_repo, issues_dir), issues_dir


def _approve(
    app: OrchestratorApp,
    issues_dir: Path,
    number: int,
    branch: str,
    relpath: str,
) -> str:
    head = _make_branch(app.repo_root, branch, relpath, f"{relpath} = 1\n")
    _seed_approved(app, issues_dir, number, branch, head)
    return head


def _approved_lane(lane_repo: Path) -> tuple[OrchestratorApp, str]:
    app, issues_dir = _new_lane(lane_repo)
    return app, _approve(app, issues_dir, 7, "agent/issue-7-x", "a.py")


def _record(app: OrchestratorApp, number: int = 7) -> dict[str, Any]:
    return load_state_locked(app.paths.state_file)["prs"][str(number)]


def _set_record_fields(app: OrchestratorApp, number: int, **fields: Any) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(number)].update(fields)
        save_state(app.paths.state_file, state)


def _counters(record: dict[str, Any]) -> tuple[int, int, int]:
    return (
        int(record.get("local_suite_resync_count") or 0),
        int(record.get("local_suite_orphan_count") or 0),
        int(record.get("local_suite_infra_relaunch_count") or 0),
    )


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_pid_file(
    app: OrchestratorApp,
    number: int,
    *,
    pid: int,
    head_sha: str,
    process_start_time: float | None = None,
    started_at: str | None = None,
) -> None:
    paths = _gate_paths(app, number)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        paths.pid_file,
        {
            "pid": pid,
            "process_start_time": process_start_time,
            "cwd": str(app.repo_root),
            "suite_argv": ["python", "-c", "pass"],
            "head_sha": head_sha,
            "base_sha": branch_head_sha(app.repo_root, "main"),
            "started_at": started_at or _now_iso(),
        },
    )


def _write_result(
    app: OrchestratorApp,
    number: int,
    *,
    head_sha: str,
    ok: bool,
    returncode: int | None = None,
    duration_seconds: float = 0.1,
) -> None:
    paths = _gate_paths(app, number)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        paths.result,
        {
            "pid": UNALLOCATABLE_PID,
            "process_start_time": None,
            "cwd": str(app.repo_root),
            "suite_argv": ["python", "-c", "pass"],
            "head_sha": head_sha,
            "base_sha": branch_head_sha(app.repo_root, "main"),
            "started_at": _now_iso(),
            "returncode": (0 if ok else 1) if returncode is None else returncode,
            "ok": ok,
            "error": None,
            "ended_at": _now_iso(),
            "duration_seconds": duration_seconds,
        },
    )


def _assert_crash_window_recovery(
    app: OrchestratorApp,
    journal: GateJournal,
    *,
    outcome: str,
    reason: str | None,
    expected_counters: tuple[int, int, int],
    adopted: bool,
) -> None:
    """Run the post-crash recovery pass and assert its outcome and counter bounds."""
    spawns_before_recovery = len(journal.launch.calls)
    results = app._local_merge_approved()
    spawns_after_recovery = len(journal.launch.calls)

    entry = results[0]
    assert entry["outcome"] == outcome
    if reason is not None:
        assert entry["reason"] == reason
    if adopted:
        assert entry["adopted"] is True
        assert spawns_after_recovery == spawns_before_recovery
    else:
        assert spawns_after_recovery == spawns_before_recovery + 1
    record = _record(app)
    assert record["status"] != "merged"
    event_kinds = [event["kind"] for event in load_state_locked(app.paths.state_file)["events"]]
    assert "merge_succeeded" not in event_kinds
    assert _counters(record) == expected_counters
    resyncs, orphans, infra_relaunches = _counters(record)
    assert 0 <= resyncs <= LOCAL_SUITE_GATE_MAX_RESYNCS
    assert 0 <= orphans <= LOCAL_SUITE_GATE_MAX_ORPHANS
    assert 0 <= infra_relaunches <= LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
