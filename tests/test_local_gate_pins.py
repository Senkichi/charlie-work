"""Characterization pins for the local merge gate's crash and record-key edges."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from charlie_work import local_suite_runner
from charlie_work.atomic_write import write_json_atomic
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.local_gate_infra import LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
from charlie_work.local_lane import LocalMergeOutcome, branch_head_sha
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate

from _local_gate_async_fixtures import (
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _events_of_kind,
    _gate_paths,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
)
from _local_gate_journal import SimulatedCrash, install_gate_journal
from charlie_work.orchestration import local_gate_finalize, local_merge_gate
from charlie_work.orchestration.local_merge_gate import (
    LOCAL_SUITE_CLAIM_FIELDS,
    LOCAL_SUITE_GATE_MAX_ORPHANS,
    LOCAL_SUITE_GATE_MAX_RESYNCS,
)

CLAIM_KEYS = set(LOCAL_SUITE_CLAIM_FIELDS)
COUNTER_KEYS = {
    "local_suite_resync_count",
    "local_suite_orphan_count",
    "local_suite_infra_relaunch_count",
}
HEAL_KEYS = {
    "local_suite_pid",
    "local_suite_process_start_time",
    "local_suite_started_at",
}
CLAIM_KEY_CONTRACT = (
    "these record keys are a cross-version contract, because during a self-deploy an old "
    "and a new supervisor read each other's claims, so a key is never renamed, added or "
    "dropped without a migration"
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
                    elif entry.op == "kill" and entry.detail.get("pid") == pid:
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
    _adopt_and_approve(app, issues_dir, number, branch, head)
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
            "returncode": 0 if ok else 1,
            "ok": ok,
            "error": None,
            "ended_at": _now_iso(),
            "duration_seconds": 0.1,
        },
    )


def _install_read_log(monkeypatch: pytest.MonkeyPatch, probe: JournalProbe) -> list[Any]:
    log: list[Any] = []
    real_read_result = local_suite_runner.read_gate_result
    real_read_pid = local_suite_runner.read_gate_pid
    real_probe = probe.is_alive
    real_save_state = WriteGate.save_state

    def read_result(paths: local_suite_runner.SuiteGatePaths) -> dict[str, Any] | None:
        log.append("result")
        return real_read_result(paths)

    def read_pid(paths: local_suite_runner.SuiteGatePaths) -> dict[str, Any] | None:
        log.append("pid_file")
        return real_read_pid(paths)

    def is_alive(pid: int | None, start_time: float | None = None) -> bool:
        log.append(("probe", pid))
        return real_probe(pid, start_time)

    def save_state_with_log(self: WriteGate, data: dict[str, Any]) -> dict[str, Any]:
        log.append("save")
        return real_save_state(self, data)

    monkeypatch.setattr(local_suite_runner, "read_gate_result", read_result)
    monkeypatch.setattr(local_suite_runner, "read_gate_pid", read_pid)
    monkeypatch.setattr(probe, "is_alive", is_alive)
    monkeypatch.setattr(WriteGate, "save_state", save_state_with_log)
    return log


def _through_first_save(log: list[Any], *, include_save: bool = False) -> list[Any]:
    prefix: list[Any] = []
    for item in log:
        if item == "save":
            if include_save:
                prefix.append(item)
            return prefix
        prefix.append(item)
    return prefix


def _spy_gate_updates(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    original = OrchestratorApp._local_gate_update

    def spy(
        self: OrchestratorApp,
        pr_key: str,
        updates: dict[str, Any],
        *,
        event: tuple[str, dict[str, Any]] | None = None,
    ) -> None:
        calls.append((pr_key, dict(updates)))
        original(self, pr_key, updates, event=event)

    monkeypatch.setattr(OrchestratorApp, "_local_gate_update", spy)
    return calls


def test_stale_green_pairing_relaunch_counters(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    """A stale deferred-green pairing relaunches as a bounded resync."""
    app, _head = _approved_lane(lane_repo)
    _set_record_fields(
        app,
        7,
        local_suite_passed_head="0" * 40,
        local_suite_passed_base=branch_head_sha(lane_repo, "main"),
        local_suite_resync_count=2,
        local_suite_orphan_count=1,
        local_suite_infra_relaunch_count=1,
    )
    journal, _probe = _install_journal(monkeypatch, fake_host)
    updates = _spy_gate_updates(monkeypatch)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "resync"
    first_write = updates[0][1]
    assert first_write == {
        "local_suite_passed_head": None,
        "local_suite_passed_base": None,
        "local_suite_resync_count": 3,
        "local_suite_orphan_count": 1,
        "local_suite_infra_relaunch_count": 1,
    }
    launched = _events_of_kind(app, "local_suite_launched")
    assert launched[-1]["payload"]["reason"] == "resync"
    claim_update = updates[-1][1]
    assert claim_update["local_suite_resync_count"] == 3
    assert claim_update["local_suite_orphan_count"] == 1
    assert claim_update["local_suite_infra_relaunch_count"] == 1
    assert journal.launch.calls


def test_crash_between_claim_clear_and_relaunch_claim_write(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    """A crash inside a relaunch does not restart the episode counters."""
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(
        app, lane_repo, 7, head, resync_count=1, orphan_count=1, infra_relaunch_count=0
    )
    journal, _probe = _install_journal(monkeypatch, fake_host)
    journal.crash_before(3)

    with pytest.raises(SimulatedCrash):
        app._local_merge_approved()

    record = _record(app)
    assert all(field in record and record[field] is None for field in LOCAL_SUITE_CLAIM_FIELDS)
    assert _counters(record) == (1, 1, 0)

    updates = _spy_gate_updates(monkeypatch)
    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_launched"
    assert results[0]["reason"] == "new"
    assert _counters(_record(app)) == (1, 1, 0)
    claim_update = updates[-1][1]
    assert claim_update["local_suite_resync_count"] == 1
    assert claim_update["local_suite_orphan_count"] == 1
    assert claim_update["local_suite_infra_relaunch_count"] == 0


def test_adopt_rebuilds_claim_with_record_counters(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    """Adopt copies the record's pre-bump counters: a crash between a relaunch's
    spawn and its claim write loses one increment."""
    app, head = _approved_lane(lane_repo)
    _set_record_fields(
        app,
        7,
        local_suite_resync_count=2,
        local_suite_orphan_count=1,
        local_suite_infra_relaunch_count=1,
    )
    _write_pid_file(app, 7, pid=4242, head_sha=head)
    journal, _probe = _install_journal(monkeypatch, fake_host, alive={4242: None})
    updates = _spy_gate_updates(monkeypatch)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_running"
    assert results[0]["adopted"] is True
    assert len(journal.saves()) == 1
    assert journal.launch.calls == []
    assert len(updates) == 1
    update = updates[0][1]
    assert set(update) == CLAIM_KEYS | COUNTER_KEYS
    assert (
        update["local_suite_resync_count"],
        update["local_suite_orphan_count"],
        update["local_suite_infra_relaunch_count"],
    ) == (2, 1, 1)


def test_read_order_head_matched_result(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(app, lane_repo, 7, head)
    _write_result(app, 7, head_sha=head, ok=False)
    paths = _gate_paths(app, 7)
    paths.log.write_text("=== 1 failed, 2 passed in 0.1s ===\n", encoding="utf-8")
    _journal, probe = _install_journal(monkeypatch, fake_host)
    log = _install_read_log(monkeypatch, probe)

    results = app._local_merge_approved()

    assert _through_first_save(log) == ["result"]
    assert not [item for item in log if isinstance(item, tuple) and item[0] == "probe"]
    assert results[0]["outcome"] == "suite_failed"
    assert results[0]["routed_to"] == "rework"
    assert _record(app)["status"] == "rework_requested"


@pytest.mark.parametrize(
    ("stored_pid", "expected"),
    [
        (UNALLOCATABLE_PID, ["result", ("probe", UNALLOCATABLE_PID), "pid_file", "result"]),
        (True, ["result", ("probe", True), "pid_file", "result"]),
        ("abc", ["result", "pid_file", "result"]),
        (-5, ["result", "pid_file", "result"]),
        (3.5, ["result", "pid_file", "result"]),
        (0, None),
    ],
    ids=["unallocatable", "true", "string", "negative", "float", "zero"],
)
def test_read_order_claim_pid_shapes(
    stored_pid: Any,
    expected: list[Any] | None,
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(app, lane_repo, 7, head)
    _set_record_fields(app, 7, local_suite_pid=stored_pid)
    _journal, probe = _install_journal(monkeypatch, fake_host)
    log = _install_read_log(monkeypatch, probe)

    results = app._local_merge_approved()

    if expected is None:
        assert results[0]["outcome"] == "suite_launched"
        assert results[0]["reason"] == "new"
    else:
        assert _through_first_save(log) == expected


@pytest.mark.parametrize("stored_alive", [True, False], ids=["alive", "dead"])
def test_read_order_pid_file_only_for_dead_claim(
    stored_alive: bool,
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    app, head = _approved_lane(lane_repo)
    _seed_dead_claim(app, lane_repo, 7, head)
    started_at = str(_record(app)["local_suite_started_at"])
    _set_record_fields(app, 7, local_suite_pid=4243)
    _write_pid_file(app, 7, pid=4242, head_sha=head, started_at=started_at)
    # A prior duration sample keeps ``effective_suite_timeout`` from scanning the
    # artifact dir; the pin is the poll's own read order, not that fallback read.
    app._local_gate_event("local_suite_ok", {"pr_number": 7, "duration_seconds": 1.0})
    alive = {4242: None} | ({4243: None} if stored_alive else {})
    journal, probe = _install_journal(monkeypatch, fake_host, alive=alive)
    log = _install_read_log(monkeypatch, probe)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "suite_running"
    if stored_alive:
        assert _through_first_save(log, include_save=True) == ["result", ("probe", 4243)]
        assert "save" not in log
    else:
        assert _through_first_save(log, include_save=True) == [
            "result",
            ("probe", 4243),
            "pid_file",
            ("probe", 4242),
            "save",
        ]
        heal_save = journal.saves()[0]
        assert set(heal_save.changed) <= HEAL_KEYS
        assert heal_save.changed["local_suite_pid"] == 4242


def test_deferred_landed_finalize_does_not_hold_the_gate(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, issues_dir = _new_lane(lane_repo)
    _approve(app, issues_dir, 7, "agent/issue-7-x", "a.py")
    _approve(app, issues_dir, 8, "agent/issue-8-y", "b.py")
    real_branch_diff = local_merge_gate.branch_diff

    def branch_diff_for_seven(repo_root: Path, base_ref: str, branch: str) -> str:
        if branch == "agent/issue-7-x":
            return ""
        return real_branch_diff(repo_root, base_ref, branch)

    monkeypatch.setattr(local_merge_gate, "branch_diff", branch_diff_for_seven)
    monkeypatch.setattr(
        local_gate_finalize,
        "merge_branch_into_base",
        lambda *args, **kwargs: LocalMergeOutcome(
            status="deferred", fast_forward=False, merged_sha=None, detail="dirty base"
        ),
    )
    _journal, _probe = _install_journal(monkeypatch, fake_host)

    results = app._local_merge_approved()

    by_pr = {entry["pr"]: entry for entry in results}
    assert by_pr[7]["outcome"] == "deferred"
    assert by_pr[8]["outcome"] == "suite_launched"


def test_left_approved_clears_stale_green_pairing_first(
    lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, head = _approved_lane(lane_repo)
    _set_record_fields(
        app,
        7,
        status="reviewing",
        local_suite_passed_head=head,
        local_suite_passed_base=branch_head_sha(lane_repo, "main"),
        local_suite_argv=["python", "-c", "pass"],
    )
    _seed_dead_claim(app, lane_repo, 7, head)
    _set_record_fields(app, 7, local_suite_process_start_time=123.0)
    journal, _probe = _install_journal(monkeypatch, fake_host)

    results = app._local_merge_approved()

    assert results[0]["outcome"] == "gate_aborted"
    assert journal.saves()[0].changed == {
        "local_suite_passed_head": None,
        "local_suite_passed_base": None,
    }
    clear_index = next(
        index
        for index, entry in enumerate(journal.entries)
        if entry.op == "save" and set(entry.changed) == CLAIM_KEYS
    )
    later_saves = [entry for entry in journal.entries[clear_index + 1 :] if entry.op == "save"]
    assert later_saves[0].event_kinds == ("local_merge_deferred",)


@pytest.mark.parametrize("shape", ["launch", "adopt", "clear", "heal"])
def test_claim_key_shapes(
    shape: str, lane_repo: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    app, head = _approved_lane(lane_repo)
    alive: dict[int, float | None] = {}
    if shape == "adopt":
        alive[4242] = None
        _write_pid_file(app, 7, pid=4242, head_sha=head)
    elif shape == "clear":
        _seed_dead_claim(app, lane_repo, 7, head)
    elif shape == "heal":
        _seed_dead_claim(app, lane_repo, 7, head)
        started_at = str(_record(app)["local_suite_started_at"])
        _set_record_fields(app, 7, local_suite_pid=4243)
        alive[4242] = None
        _write_pid_file(app, 7, pid=4242, head_sha=head, started_at=started_at)
    _journal, _probe = _install_journal(monkeypatch, fake_host, alive=alive)
    updates = _spy_gate_updates(monkeypatch)

    app._local_merge_approved()

    assert LOCAL_SUITE_CLAIM_FIELDS == (
        "local_suite_pid",
        "local_suite_process_start_time",
        "local_suite_started_at",
        "local_suite_log",
        "local_suite_gate_dir",
        "local_suite_head",
        "local_suite_base_sha",
        "local_suite_argv",
    ), CLAIM_KEY_CONTRACT
    expected = {
        "launch": CLAIM_KEYS | COUNTER_KEYS,
        "adopt": CLAIM_KEYS | COUNTER_KEYS,
        "clear": CLAIM_KEYS,
        "heal": HEAL_KEYS,
    }[shape]
    update = dict(updates[0][1]) if shape in {"clear", "heal"} else dict(updates[-1][1])
    assert set(update) == expected, CLAIM_KEY_CONTRACT


@pytest.mark.parametrize(
    ("row", "crash_at", "outcome", "reason", "expected_counters", "adopted"),
    [
        ("launch-save1", 1, "suite_launched", "new", (0, 0, 0), False),
        ("launch-spawn", 2, "suite_launched", "new", (0, 0, 0), False),
        ("launch-save2", 3, "suite_running", None, (0, 0, 0), True),
        ("timeout-kill", 1, "suite_launched", "infra_relaunch", (0, 0, 1), False),
        ("timeout-save1", 2, "suite_launched", "orphaned_gate", (0, 1, 0), False),
        ("timeout-save2", 3, "suite_launched", "new", (0, 0, 0), False),
        ("timeout-save3", 4, "suite_launched", "new", (0, 0, 0), False),
        ("timeout-save4", 5, "suite_launched", "new", (0, 0, 0), False),
        ("timeout-spawn", 6, "suite_launched", "new", (0, 0, 0), False),
        ("timeout-save5", 7, "suite_running", None, (0, 0, 0), True),
    ],
    ids=[
        "launch-save1",
        "launch-spawn",
        "launch-save2",
        "timeout-kill",
        "timeout-save1",
        "timeout-save2",
        "timeout-save3",
        "timeout-save4",
        "timeout-spawn",
        "timeout-save5",
    ],
)
def test_crash_window_recovery(
    row: str,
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
    _set_record_fields(
        app,
        7,
        local_suite_resync_count=0,
        local_suite_orphan_count=0,
        local_suite_infra_relaunch_count=0,
    )
    journal, _probe = _install_journal(monkeypatch, fake_host)
    if row.startswith("timeout-"):
        first = app._local_merge_approved()
        assert first[0]["outcome"] == "suite_launched"
        started = datetime.fromisoformat(
            str(_record(app)["local_suite_started_at"]).replace("Z", "+00:00")
        )
        target = started + timedelta(seconds=3700)
        journal.clock.advance((target - journal.clock.now()).total_seconds())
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
    bounds = {
        "local_suite_resync_count": LOCAL_SUITE_GATE_MAX_RESYNCS,
        "local_suite_orphan_count": LOCAL_SUITE_GATE_MAX_ORPHANS,
        "local_suite_infra_relaunch_count": LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES,
    }
    for save in journal.saves():
        for key, bound in bounds.items():
            value = save.changed.get(key)
            if value is not None:
                assert 0 <= value <= bound
