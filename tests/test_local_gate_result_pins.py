"""Crash-window and Event-payload pins for the local merge gate's result arms."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from charlie_work.atomic_write import write_json_atomic
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.instrumentation import query_events
from charlie_work.local_gate_infra import LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
from charlie_work.local_lane import branch_head_sha
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (
    UNALLOCATABLE_PID,
    _seed_approved,
    _commit_file,
    _events_of_kind,
    _gate_paths,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
)
from _local_gate_journal import JournalEntry, SimulatedCrash, install_gate_journal
from charlie_work.orchestration.local_merge_gate import (
    LOCAL_SUITE_GATE_MAX_ORPHANS,
    LOCAL_SUITE_GATE_MAX_RESYNCS,
)


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-gate-pins-"))


class JournalProbe(FakeProcessProbe):
    """Liveness for the fake gate pid derived from the journal's spawn/kill edges."""

    def __init__(self, alive: dict[int, float | None] | None = None) -> None:
        super().__init__(alive)
        self.journal: Any = None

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
                        latest = "kill"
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
) -> tuple[Any, JournalProbe]:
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


def _mark_fake_runner_exited(journal: Any) -> None:
    journal.entries.append(JournalEntry(op="exit", detail={"pid": UNALLOCATABLE_PID}))


def _launch_then_write_result(
    app: OrchestratorApp,
    lane_repo: Path,
    journal: Any,
    *,
    ok: bool,
    returncode: int | None = None,
    duration_seconds: float = 0.1,
    tail: str | None = None,
    move_base: bool = False,
) -> tuple[str, list[str]]:
    first = app._local_merge_approved()
    assert first[0]["outcome"] == "suite_launched"
    assert first[0]["reason"] == "new"
    record = _record(app)
    gate_head = str(record["local_suite_head"])
    argv = list(record["local_suite_argv"])
    _write_result(
        app,
        7,
        head_sha=gate_head,
        ok=ok,
        returncode=returncode,
        duration_seconds=duration_seconds,
    )
    if tail is not None:
        _gate_paths(app, 7).log.write_bytes(tail.encode("utf-8"))
    if move_base:
        _commit_file(lane_repo, "base-move.py", "x = 1\n", "base move")
    _mark_fake_runner_exited(journal)
    return gate_head, argv


def _advance_claim_age(app: OrchestratorApp, journal: Any, seconds: float) -> None:
    started = datetime.fromisoformat(
        str(_record(app)["local_suite_started_at"]).replace("Z", "+00:00")
    )
    target = started + timedelta(seconds=seconds)
    journal.clock.advance((target - journal.clock.now()).total_seconds())


@pytest.mark.parametrize(
    ("arm", "crash_at", "outcome", "reason", "expected_counters", "adopted"),
    [
        ("drift", 1, "suite_launched", "resync", (1, 0, 0), False),
        ("drift", 2, "suite_launched", "new", (0, 0, 0), False),
        ("drift", 3, "suite_launched", "new", (0, 0, 0), False),
        ("drift", 4, "suite_running", None, (0, 0, 0), True),
        ("infra", 1, "suite_launched", "infra_relaunch", (0, 0, 1), False),
        ("infra", 2, "suite_launched", "new", (0, 0, 0), False),
        ("infra", 3, "suite_launched", "new", (0, 0, 0), False),
        ("infra", 4, "suite_launched", "new", (0, 0, 0), False),
        ("infra", 5, "suite_running", None, (0, 0, 0), True),
    ],
    ids=[
        "drift-save1",
        "drift-save2",
        "drift-spawn",
        "drift-save3",
        "infra-result-save1",
        "infra-result-save2",
        "infra-result-save3",
        "infra-result-spawn",
        "infra-result-save4",
    ],
)
def test_recorded_result_relaunch_crash_window_recovery(
    arm: str,
    crash_at: int,
    outcome: str,
    reason: str | None,
    expected_counters: tuple[int, int, int],
    adopted: bool,
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    if arm == "drift":
        _launch_then_write_result(app, lane_repo, journal, ok=True, move_base=True)
    else:
        _launch_then_write_result(
            app,
            lane_repo,
            journal,
            ok=False,
            returncode=1,
            tail="....... [ 12%]\n",
        )
    journal.crash_before(crash_at)

    with pytest.raises(SimulatedCrash):
        app._local_merge_approved()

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


@pytest.mark.parametrize(
    ("crash_at", "suite_ok_events"),
    [(1, 1), (2, 0)],
    ids=["before-result-write", "before-suite-ok-event"],
)
def test_green_recorded_result_crash_before_finalize_recovery(
    crash_at: int,
    suite_ok_events: int,
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    _launch_then_write_result(app, lane_repo, journal, ok=True, duration_seconds=12.5)
    journal.crash_before(crash_at)

    with pytest.raises(SimulatedCrash):
        app._local_merge_approved()

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "merged"
    assert len(journal.launch.calls) == 1
    assert _record(app)["status"] == "merged"
    assert len(_events_of_kind(app, "local_suite_result")) == 1
    assert len(_events_of_kind(app, "local_suite_ok")) == suite_ok_events
    assert len(_events_of_kind(app, "merge_succeeded")) == 1


def test_red_recorded_result_crash_before_result_write_recovery(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    _launch_then_write_result(
        app,
        lane_repo,
        journal,
        ok=False,
        returncode=3,
        tail="=== 1 failed, 2 passed in 0.1s ===\n",
    )
    journal.crash_before(1)

    with pytest.raises(SimulatedCrash):
        app._local_merge_approved()

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_failed"
    assert results[0]["routed_to"] == "rework"
    assert _record(app)["status"] == "rework_requested"
    assert len(journal.launch.calls) == 1
    assert len(_events_of_kind(app, "local_suite_result")) == 1
    assert len(_events_of_kind(app, "local_suite_failed")) == 1


def test_timeout_result_event_payload_includes_kill_report(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    first = app._local_merge_approved()
    assert first[0]["outcome"] == "suite_launched"
    record = _record(app)
    gate_head = str(record["local_suite_head"])
    argv = list(record["local_suite_argv"])
    tail = "suite still running\n"
    _gate_paths(app, 7).log.write_bytes(tail.encode("utf-8"))
    _advance_claim_age(app, journal, 3601)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "infra_relaunch"
    timed_out = [
        event
        for event in _events_of_kind(app, "local_suite_result")
        if event["payload"].get("timed_out")
    ]
    assert len(timed_out) == 1
    assert timed_out[0]["payload"] == {
        "pr_number": 7,
        "issue_number": 7,
        "ok": False,
        "timed_out": True,
        "timeout_seconds": 3600,
        "pid": UNALLOCATABLE_PID,
        "killed_pids": [],
        "argv": argv,
        "head_sha": gate_head,
        "tail": tail,
    }


def test_result_event_tail_is_bounded_and_suite_ok_carries_duration(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    bounded_tail = "T" * 4000
    gate_head, argv = _launch_then_write_result(
        app,
        lane_repo,
        journal,
        ok=True,
        duration_seconds=12.5,
        tail=("P" * 997) + bounded_tail,
    )

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "merged"
    result_events = _events_of_kind(app, "local_suite_result")
    assert len(result_events) == 1
    assert result_events[0]["payload"] == {
        "pr_number": 7,
        "issue_number": 7,
        "ok": True,
        "argv": argv,
        "returncode": 0,
        "head_sha": gate_head,
        "tail": bounded_tail,
        "duration_seconds": 12.5,
    }
    ok_events = _events_of_kind(app, "local_suite_ok")
    assert len(ok_events) == 1
    assert ok_events[0]["payload"] == {
        "pr_number": 7,
        "issue_number": 7,
        "argv": argv,
        "returncode": 0,
        "head_sha": gate_head,
        "duration_seconds": 12.5,
    }


def test_infra_relaunched_event_is_warning_with_result_payload(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    _launch_then_write_result(
        app,
        lane_repo,
        journal,
        ok=False,
        returncode=1,
        duration_seconds=4.5,
        tail="....... [ 12%]\n",
    )

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "infra_relaunch"
    events = query_events(app.paths.state_file, kind="local_suite_infra_relaunched")
    assert len(events) == 1
    assert events[0]["level"] == "warning"
    assert events[0]["payload"] == {
        "pr_number": 7,
        "issue_number": 7,
        "outcome": "suite_killed",
        "returncode": 1,
        "relaunch_count": 1,
        "duration_seconds": 4.5,
    }


def test_red_result_rework_note_exact_text(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    tail = "=== 1 failed, 2 passed in 0.1s ===\n"
    _gate_head, argv = _launch_then_write_result(
        app,
        lane_repo,
        journal,
        ok=False,
        returncode=3,
        tail=tail,
    )

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_failed"
    assert argv == ["python", "-c", "pass", "-q", "--tb=short"]
    note = (app.paths.prs / "pr-7" / "rework-dispatch-note.txt").read_text(encoding="utf-8")
    assert note == (
        "The full test suite failed on your branch after the base merge "
        "(python -c pass -q --tb=short, exit 3). "
        "The code changes are already approved; fix the failing tests. "
        "Tail of the suite output:\n\n"
        "```\n"
        "=== 1 failed, 2 passed in 0.1s ===\n"
        "\n"
        "```"
    )


def test_heal_rejects_live_pid_file_for_a_different_head(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(app, lane_repo, 7, head)
    _write_pid_file(
        app,
        7,
        pid=4242,
        head_sha="0" * 40,
        process_start_time=123.0,
    )
    journal, _probe = _install_journal(monkeypatch, fake_host, alive={4242: 123.0})

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "orphaned_gate"
    assert len(journal.launch.calls) == 1
    record = _record(app)
    assert record["local_suite_pid"] == UNALLOCATABLE_PID
    assert record["local_suite_pid"] != 4242
    assert record["local_suite_orphan_count"] == 1


def test_heal_falls_back_to_the_claim_started_at(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(app, lane_repo, 7, head)
    original_started_at = str(_record(app)["local_suite_started_at"])
    paths = _gate_paths(app, 7)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        paths.pid_file,
        {
            "pid": 4242,
            "process_start_time": 123.0,
            "cwd": str(app.repo_root),
            "suite_argv": ["python", "-c", "pass"],
            "head_sha": head,
            "base_sha": branch_head_sha(app.repo_root, "main"),
            "started_at": None,
        },
    )
    journal, _probe = _install_journal(monkeypatch, fake_host, alive={4242: 123.0})

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_running"
    assert results[0]["pid"] == 4242
    assert not journal.launch.calls
    record = _record(app)
    assert record["local_suite_pid"] == 4242
    assert record["local_suite_process_start_time"] == 123.0
    assert record["local_suite_started_at"] == original_started_at


def test_timeout_boundary_exactly_at_the_limit_does_not_time_out(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, _head = _approved_lane(lane_repo)
    journal, _probe = _install_journal(monkeypatch, fake_host)
    first = app._local_merge_approved()
    assert first[0]["outcome"] == "suite_launched"
    _advance_claim_age(app, journal, 3600)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_running"
    assert results[0]["pid"] == UNALLOCATABLE_PID
    assert len(journal.launch.calls) == 1
    assert not [entry for entry in journal.entries if entry.op == "kill"]
    timed_out = [
        event
        for event in _events_of_kind(app, "local_suite_result")
        if event["payload"].get("timed_out")
    ]
    assert not timed_out
