"""Characterize today's local merge-gate behaviour through ``_local_merge_approved``.

The rows are the behavioural oracle for the gate restructuring series: each
arrangement drives exactly one pass through the public delegate and pins the
ordered save/kill/launch/log-tail operations, the gate keys each save changes,
the events on those saves, and the returned entry. No production behaviour is
exercised through private reimplementation; the only direct state writes are
the row arrangements themselves.
"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from charlie_work import local_suite_runner
from charlie_work.atomic_write import write_json_atomic
from charlie_work.local_gate_infra import LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
from charlie_work.local_lane import worktree_for_branch
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (
    UNALLOCATABLE_PID,
    _adopt_and_approve,
    _commit_file,
    _gate_paths,
    _git,
    _init_repo,
    _lane_app,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
)
from _local_gate_journal import install_gate_journal
from charlie_work.orchestration.local_merge_gate import (
    LOCAL_GATE_ABORT_STREAK_LIMIT,
    LOCAL_SUITE_GATE_MAX_ORPHANS,
    LOCAL_SUITE_GATE_MAX_RESYNCS,
)

BRANCH = "agent/issue-7-x"
STARTED_AT = "2026-12-11T00:00:00Z"
SUITE_ARGV = ["python", "-c", "pass", "-q", "--tb=short"]
CLAIM_KEYS = (
    "local_suite_pid",
    "local_suite_started_at",
    "local_suite_log",
    "local_suite_gate_dir",
    "local_suite_head",
    "local_suite_base_sha",
    "local_suite_argv",
)
RESYNC = "local_suite_resync_count"
ORPHAN = "local_suite_orphan_count"
INFRA = "local_suite_infra_relaunch_count"


class _AnyValue:
    def __repr__(self) -> str:
        return "ANY"


ANY = _AnyValue()
PATCH_ID = object()
BRANCH_HEAD = object()


@pytest.fixture
def lane_repo() -> Path:
    """Real git repo under the system temp dir, as in the attach-failure lane."""
    return Path(tempfile.mkdtemp(prefix="cw-gate-characterization-"))


def _record(app: OrchestratorApp) -> dict[str, Any]:
    return load_state_locked(app.paths.state_file)["prs"]["7"]


def _update_record(app: OrchestratorApp, **updates: Any) -> None:
    """Seed one row arrangement outside the journaled WriteGate surface."""
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["7"].update(updates)
        save_state(app.paths.state_file, state)


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_result(
    app: OrchestratorApp,
    *,
    ok: bool = True,
    returncode: int = 0,
    head_sha: str | None = None,
) -> None:
    record = _record(app)
    write_json_atomic(
        _gate_paths(app, 7).result,
        {
            "ok": ok,
            "returncode": returncode,
            "head_sha": record["local_suite_head"] if head_sha is None else head_sha,
            "base_sha": record["local_suite_base_sha"],
            "suite_argv": list(record["local_suite_argv"]),
        },
    )


def _write_pid_file(
    app: OrchestratorApp,
    *,
    pid: int,
    process_start_time: float,
    head_sha: str,
    base_sha: str,
    suite_argv: list[str],
    started_at: str,
) -> None:
    paths = _gate_paths(app, 7)
    paths.gate_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        paths.pid_file,
        {
            "pid": pid,
            "process_start_time": process_start_time,
            "cwd": str(app.repo_root),
            "suite_argv": suite_argv,
            "head_sha": head_sha,
            "base_sha": base_sha,
            "started_at": started_at,
        },
    )


def _passing_reuse_result(head_sha: str, base_sha: str, suite_argv: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "returncode": 0,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "suite_argv": list(suite_argv),
        "ended_at": _now_iso(),
    }


def _arrange(
    row_id: str,
    app: OrchestratorApp,
    lane_repo: Path,
    journal: Any,
    monkeypatch: pytest.MonkeyPatch,
    branch_head: str,
) -> None:
    if row_id == "new":
        return
    if row_id == "running":
        journal.probe._alive[UNALLOCATABLE_PID] = None
        return
    if row_id in ("timeout_below", "timeout_at"):
        journal.probe._alive[UNALLOCATABLE_PID] = None
        _update_record(app, local_suite_infra_relaunch_count=1 if row_id == "timeout_below" else 2)
        journal.clock.advance(4000)
        return
    if row_id == "heal":
        record = _record(app)
        _write_pid_file(
            app,
            pid=4242,
            process_start_time=123.0,
            head_sha=record["local_suite_head"],
            base_sha=record["local_suite_base_sha"],
            suite_argv=list(record["local_suite_argv"]),
            started_at=STARTED_AT,
        )
        journal.probe._alive[4242] = 123.0
        return
    if row_id in ("orphan_below", "orphan_at"):
        _update_record(app, local_suite_orphan_count=2 if row_id == "orphan_below" else 3)
        return
    if row_id in ("drift_below", "drift_at"):
        _update_record(app, local_suite_resync_count=2 if row_id == "drift_below" else 3)
        _write_result(app)
        _commit_file(lane_repo, "base-move.py", "x = 1\n", "base move")
        return
    if row_id in ("green_merged", "green_deferred"):
        _write_result(app)
        if row_id == "green_deferred":
            (lane_repo / "a.py").write_text("untracked\n", encoding="utf-8")
        return
    if row_id == "red_summary":
        _write_result(app, ok=False, returncode=3)
        _gate_paths(app, 7).log.write_text(
            "=== 1 failed, 2 passed in 0.1s ===\n", encoding="utf-8"
        )
        return
    if row_id in ("red_bare_below", "red_bare_at"):
        _update_record(
            app,
            local_suite_infra_relaunch_count=1 if row_id == "red_bare_below" else 2,
        )
        _write_result(app, ok=False, returncode=1)
        _gate_paths(app, 7).log.write_text("....... [ 12%]\n", encoding="utf-8")
        return
    if row_id == "stale_epoch":
        _write_result(app, head_sha="0" * 40)
        return
    if row_id == "malformed_pid":
        _update_record(app, local_suite_pid="abc")
        journal.probe.calls.clear()
        return
    if row_id in ("left_approved", "left_at_limit", "left_rebaseline"):
        updates: dict[str, Any] = {"status": "needs_rework"}
        patch_id = _record(app).get("reviewed_patch_id")
        if row_id == "left_at_limit":
            updates.update(
                local_gate_abort_streak=2,
                local_gate_abort_streak_patch_id=patch_id,
            )
        elif row_id == "left_rebaseline":
            updates.update(
                local_gate_abort_streak=2,
                local_gate_abort_streak_patch_id="old-patch-id",
            )
        _update_record(app, **updates)
        return
    if row_id == "reuse_hit":
        monkeypatch.setattr(
            local_suite_runner,
            "reusable_gate_result",
            lambda paths, *, head_sha, base_sha, suite_argv: _passing_reuse_result(
                head_sha, base_sha, suite_argv
            ),
        )
        return
    if row_id == "reuse_then_drift":
        calls: list[tuple[str, str]] = []

        def reuse_once(paths: Any, *, head_sha: str, base_sha: str, suite_argv: Any) -> Any:
            calls.append((head_sha, base_sha))
            if len(calls) > 1:
                return None
            _commit_file(lane_repo, "moved-base.py", "x = 1\n", "base moves during reuse")
            return _passing_reuse_result(head_sha, base_sha, suite_argv)

        monkeypatch.setattr(local_suite_runner, "reusable_gate_result", reuse_once)
        return
    if row_id == "adopt":
        _write_pid_file(
            app,
            pid=4242,
            process_start_time=77.0,
            head_sha=branch_head,
            base_sha="b",
            suite_argv=["x"],
            started_at=STARTED_AT,
        )
        journal.probe._alive[4242] = 77.0
        return
    if row_id == "branch_gone":
        worktree = worktree_for_branch(lane_repo, BRANCH)
        assert worktree is not None
        _git(lane_repo, "worktree", "remove", "--force", str(worktree))
        _git(lane_repo, "branch", "-D", BRANCH)
        return
    if row_id == "head_moved":
        worktree = worktree_for_branch(lane_repo, BRANCH)
        assert worktree is not None
        _commit_file(worktree, "moved.py", "m = 1\n", "head move")
        return
    raise AssertionError(f"no arrangement for row {row_id}")


def _save(
    pr_number: int | None,
    changed: dict[str, Any],
    status: str | None,
    events: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {"pr_number": pr_number, "changed": changed, "status": status, "events": events}


def _event_save(kind: str) -> dict[str, Any]:
    return _save(None, {}, None, (kind,))


def _empty_save() -> dict[str, Any]:
    return _save(None, {}, None)


def _cleared_save(status: str = "approved", *, event: str | None = None) -> dict[str, Any]:
    return _save(
        7,
        {key: None for key in CLAIM_KEYS},
        status,
        (event,) if event is not None else (),
    )


def _claim_save(counters: dict[str, int]) -> dict[str, Any]:
    changed: dict[str, Any] = {
        "local_suite_pid": UNALLOCATABLE_PID,
        "local_suite_started_at": ANY,
        "local_suite_log": ANY,
        "local_suite_gate_dir": ANY,
        "local_suite_head": ANY,
        "local_suite_base_sha": ANY,
        "local_suite_argv": SUITE_ARGV,
    }
    changed.update(counters)
    return _save(7, changed, "approved", ("local_suite_launched",))


def _result_save(*, passed: bool) -> dict[str, Any]:
    changed: dict[str, Any] = {key: None for key in CLAIM_KEYS}
    if passed:
        changed.update({"local_suite_passed_head": ANY, "local_suite_passed_base": ANY})
    return _save(7, changed, "approved", ("local_suite_result",))


def _reuse_result_save() -> dict[str, Any]:
    return _save(
        7,
        {"local_suite_passed_head": ANY, "local_suite_passed_base": ANY},
        "approved",
        ("local_suite_result",),
    )


def _terminal_save(*, include_relaunch_resets: bool = False) -> dict[str, Any]:
    changed: dict[str, Any] = {
        "local_gate_abort_streak": 0,
        "local_suite_failed_rework_attempts": 0,
        "local_suite_passed_head": None,
        "local_suite_passed_base": None,
    }
    if include_relaunch_resets:
        changed["local_suite_resync_count"] = 0
        changed["local_suite_orphan_count"] = 0
        changed["local_suite_infra_relaunch_count"] = 0
    return _save(7, changed, "merged", ("merge_succeeded",))


def _escalated_save() -> dict[str, Any]:
    return _save(7, {}, "escalated", ("local_merge_failed",))


def _tick_save(streak: int, *, writes_patch_id: bool) -> dict[str, Any]:
    changed: dict[str, Any] = {"local_gate_abort_streak": streak}
    if writes_patch_id:
        changed["local_gate_abort_streak_patch_id"] = PATCH_ID
    return _save(7, changed, "needs_rework")


def _adopt_save() -> dict[str, Any]:
    return _save(
        7,
        {
            "local_suite_pid": 4242,
            "local_suite_process_start_time": 77.0,
            "local_suite_started_at": STARTED_AT,
            "local_suite_log": ANY,
            "local_suite_gate_dir": ANY,
            "local_suite_head": BRANCH_HEAD,
            "local_suite_base_sha": "b",
            "local_suite_argv": ["x"],
            RESYNC: 0,
            ORPHAN: 0,
            INFRA: 0,
        },
        "approved",
    )


ROWS: dict[str, dict[str, Any]] = {
    "new": {
        "first_launch": False,
        "ops": ["save", "launch", "save"],
        "saves": (
            _event_save("local_suite_selection_unavailable"),
            _claim_save({RESYNC: 0, ORPHAN: 0, INFRA: 0}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "new"},
        "final_status": "approved",
    },
    "running": {
        "first_launch": True,
        "ops": [],
        "saves": (),
        "entry": {"outcome": "suite_running", "pid": UNALLOCATABLE_PID},
        "final_status": "approved",
    },
    "timeout_below": {
        "first_launch": True,
        "ops": ["kill", "save", "log_tail", "save", "save", "save", "launch", "save"],
        "saves": (
            _cleared_save(),
            _event_save("local_suite_result"),
            _event_save("local_suite_infra_relaunched"),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({INFRA: 2}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "infra_relaunch", "timed_out": True},
        "final_status": "approved",
    },
    "timeout_at": {
        "first_launch": True,
        "ops": ["kill", "save", "log_tail", "save", "save"],
        "saves": (
            _cleared_save(),
            _event_save("local_suite_result"),
            _escalated_save(),
        ),
        "entry": {"outcome": "error", "timed_out": True},
        "detail_contains": "(suite_timed_out) 2 times",
        "final_status": "escalated",
        "escalation_reason": "local_merge_gate_infra_exhausted",
    },
    "heal": {
        "first_launch": True,
        "ops": ["save"],
        "saves": (
            _save(
                7,
                {
                    "local_suite_pid": 4242,
                    "local_suite_process_start_time": 123.0,
                    "local_suite_started_at": STARTED_AT,
                },
                "approved",
            ),
        ),
        "entry": {"outcome": "suite_running", "pid": 4242},
        "final_status": "approved",
    },
    "orphan_below": {
        "first_launch": True,
        "ops": ["save", "save", "launch", "save"],
        "saves": (
            _cleared_save(),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({ORPHAN: 3}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "orphaned_gate"},
        "final_status": "approved",
    },
    "orphan_at": {
        "first_launch": True,
        "ops": ["save", "save"],
        "saves": (_cleared_save(), _escalated_save()),
        "entry": {"outcome": "error"},
        "detail_contains": "died without writing a result 3 times",
        "final_status": "escalated",
        "escalation_reason": "local_merge_error",
    },
    "drift_below": {
        "first_launch": True,
        "ops": ["save", "save", "launch", "save"],
        "saves": (
            _cleared_save(),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({RESYNC: 3}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "resync"},
        "final_status": "approved",
    },
    "drift_at": {
        "first_launch": True,
        "ops": ["save", "save"],
        "saves": (_cleared_save(), _escalated_save()),
        "entry": {"outcome": "error"},
        "detail_contains": "base moved under the in-flight merge gate 3 times",
        "final_status": "escalated",
        "escalation_reason": "local_merge_error",
    },
    "green_merged": {
        "first_launch": True,
        "ops": ["log_tail", "save", "save", "save"],
        "saves": (
            _result_save(passed=True),
            _event_save("local_suite_ok"),
            _terminal_save(),
        ),
        "entry": {"outcome": "merged"},
        "final_status": "merged",
    },
    "green_deferred": {
        "first_launch": True,
        "ops": ["log_tail", "save", "save", "save"],
        "saves": (
            _result_save(passed=True),
            _event_save("local_suite_ok"),
            _event_save("local_merge_deferred"),
        ),
        "entry": {"outcome": "deferred"},
        "final_status": "approved",
    },
    "red_summary": {
        "first_launch": True,
        "ops": ["log_tail", "save"],
        "saves": (_result_save(passed=False),),
        "entry": {"outcome": "suite_failed", "routed_to": "rework", "returncode": 3},
        "final_status": "rework_requested",
    },
    "red_bare_below": {
        "first_launch": True,
        "ops": ["log_tail", "save", "save", "save", "launch", "save"],
        "saves": (
            _result_save(passed=False),
            _event_save("local_suite_infra_relaunched"),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({INFRA: 2}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "infra_relaunch", "returncode": 1},
        "final_status": "approved",
    },
    "red_bare_at": {
        "first_launch": True,
        "ops": ["log_tail", "save", "save"],
        "saves": (_result_save(passed=False), _escalated_save()),
        "entry": {"outcome": "error", "returncode": 1},
        "detail_contains": "(suite_killed) 2 times",
        "final_status": "escalated",
        "escalation_reason": "local_merge_gate_infra_exhausted",
    },
    "stale_epoch": {
        "first_launch": True,
        "ops": ["save", "save", "launch", "save"],
        "saves": (
            _cleared_save(),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({ORPHAN: 1}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "orphaned_gate"},
        "final_status": "approved",
    },
    "malformed_pid": {
        "first_launch": True,
        "ops": ["save", "save", "launch", "save"],
        "saves": (
            _cleared_save(),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({ORPHAN: 1}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "orphaned_gate"},
        "final_status": "approved",
    },
    "left_approved": {
        "first_launch": True,
        "ops": ["kill", "save", "save", "save"],
        "saves": (
            _cleared_save("needs_rework"),
            _event_save("local_merge_deferred"),
            _tick_save(1, writes_patch_id=True),
        ),
        "entry": {"outcome": "gate_aborted", "abort_streak": 1},
        "final_status": "needs_rework",
    },
    "left_at_limit": {
        "first_launch": True,
        "ops": ["kill", "save", "save", "save", "save"],
        "saves": (
            _cleared_save("needs_rework"),
            _event_save("local_merge_deferred"),
            _tick_save(3, writes_patch_id=False),
            _escalated_save(),
        ),
        "entry": {"outcome": "error", "abort_streak": 3},
        "detail_contains": "aborted 3 consecutive",
        "final_status": "escalated",
        "escalation_reason": "local_gate_abort_streak_exceeded",
    },
    "left_rebaseline": {
        "first_launch": True,
        "ops": ["kill", "save", "save", "save"],
        "saves": (
            _cleared_save("needs_rework"),
            _event_save("local_merge_deferred"),
            _tick_save(1, writes_patch_id=True),
        ),
        "entry": {"outcome": "gate_aborted", "abort_streak": 1},
        "final_status": "needs_rework",
    },
    "reuse_hit": {
        "first_launch": False,
        "ops": ["save", "save", "log_tail", "save", "save", "save"],
        "saves": (
            _event_save("local_suite_selection_unavailable"),
            _event_save("local_merge_gate_result_reused"),
            _reuse_result_save(),
            _event_save("local_suite_ok"),
            _terminal_save(include_relaunch_resets=True),
        ),
        "entry": {"outcome": "merged", "reused_result": True},
        "final_status": "merged",
    },
    "reuse_then_drift": {
        "first_launch": False,
        "ops": ["save", "save", "save", "save", "launch", "save"],
        "saves": (
            _event_save("local_suite_selection_unavailable"),
            _event_save("local_merge_gate_result_reused"),
            _empty_save(),
            _event_save("local_suite_selection_unavailable"),
            _claim_save({RESYNC: 1, ORPHAN: 0, INFRA: 0}),
        ),
        "entry": {"outcome": "suite_launched", "reason": "resync", "reused_result": True},
        "final_status": "approved",
    },
    "adopt": {
        "first_launch": False,
        "ops": ["save"],
        "saves": (_adopt_save(),),
        "entry": {"outcome": "suite_running", "pid": 4242, "adopted": True},
        "final_status": "approved",
    },
    "branch_gone": {
        "first_launch": True,
        "ops": ["kill", "save", "save"],
        "saves": (_cleared_save(), _event_save("local_merge_deferred")),
        "entry": {"outcome": "error"},
        "detail_exact": "branch 'agent/issue-7-x' does not resolve",
        "final_status": "approved",
    },
    "head_moved": {
        "first_launch": True,
        "ops": ["kill", "save", "save"],
        "saves": (_cleared_save(), _event_save("local_merge_deferred")),
        "entry": {"outcome": "skipped_head_moved"},
        "final_status": "approved",
    },
}


def _resolve(value: Any, before_record: dict[str, Any], branch_head: str) -> Any:
    if value is PATCH_ID:
        return before_record.get("reviewed_patch_id")
    if value is BRANCH_HEAD:
        return branch_head
    return value


def _assert_saves(
    actual: list[Any],
    expected: tuple[dict[str, Any], ...],
    before_record: dict[str, Any],
    branch_head: str,
) -> None:
    assert len(actual) == len(expected), [
        (entry.changed, entry.status, entry.event_kinds) for entry in actual
    ]
    for index, (entry, want) in enumerate(zip(actual, expected, strict=True)):
        label = f"save {index}"
        assert entry.pr_number == want["pr_number"], label
        assert set(entry.changed) == set(want["changed"]), (label, entry.changed)
        for key, raw_want in want["changed"].items():
            if raw_want is ANY:
                continue
            want_value = _resolve(raw_want, before_record, branch_head)
            assert entry.changed[key] == want_value, (label, key, entry.changed[key])
        assert entry.status == want["status"], label
        assert entry.event_kinds == want["events"], label


def _assert_entry(entry: dict[str, Any], spec: dict[str, Any]) -> None:
    for key, value in spec["entry"].items():
        assert entry.get(key) == value
    if "detail_contains" in spec:
        assert spec["detail_contains"] in entry.get("detail", "")
    if "detail_exact" in spec:
        assert entry.get("detail") == spec["detail_exact"]


@pytest.mark.parametrize("row_id", list(ROWS))
def test_local_merge_gate_characterization(
    row_id: str,
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host: Any,
) -> None:
    spec = ROWS[row_id]
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    branch_head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, branch_head)
    journal = install_gate_journal(monkeypatch, fake_host)

    if spec["first_launch"]:
        first = app._local_merge_approved()[0]
        assert first["outcome"] == "suite_launched"
        assert first["reason"] == "new"
    _arrange(row_id, app, lane_repo, journal, monkeypatch, branch_head)
    before_record = dict(_record(app))
    journal.clear()

    entry = app._local_merge_approved()[0]

    assert journal.ops() == spec["ops"]
    _assert_saves(journal.saves(), spec["saves"], before_record, branch_head)
    _assert_entry(entry, spec)
    record = _record(app)
    assert record["status"] == spec["final_status"]
    if "escalation_reason" in spec:
        assert record.get("escalation_reason") == spec["escalation_reason"]

    if row_id == "stale_epoch":
        assert not _gate_paths(app, 7).result.exists()
    elif row_id == "malformed_pid":
        assert all(call[0] != "abc" for call in journal.probe.calls)
    elif row_id == "green_deferred":
        journal.clear()
        second = app._local_merge_approved()[0]
        assert journal.ops() == ["save"]
        _assert_saves(
            journal.saves(),
            (_event_save("local_merge_deferred"),),
            dict(_record(app)),
            branch_head,
        )
        assert second["outcome"] == "deferred"
        assert "launch" not in journal.ops()


def test_gate_bound_constants_stay_at_their_characterized_values() -> None:
    assert LOCAL_SUITE_GATE_MAX_ORPHANS == 3
    assert LOCAL_SUITE_GATE_MAX_RESYNCS == 3
    assert LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES == 2
    assert LOCAL_GATE_ABORT_STREAK_LIMIT == 3
