from __future__ import annotations

from pathlib import Path
from typing import Any

from _supervise_fixtures import FakeApp, _active_result, _drained_result
from charlie_work.config import SupervisorConfig
from charlie_work.host.fakes import FakeClock
from charlie_work.instrumentation import query_events
from charlie_work.supervise import run_supervised, try_acquire_supervisor_lock
from charlie_work.command_result import CommandResult


def test_run_supervised_exits_with_launch_failure_sidecar(tmp_path: Path) -> None:
    import json
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.config import SupervisorConfig

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    sidecar = sessions / "issue-1.json"
    sidecar.write_text(
        json.dumps(
            SessionRecord(
                issue_number=1,
                branch="agent/issue-1-x",
                worktree_path="/tmp/worktree",
                prompt_path="/tmp/prompt.md",
                command=("devin",),
                pid=None,
                started_at="2024-01-01T00:00:00Z",
                log_path="/tmp/issue-1.log",
                error="devin binary not found",
            ).to_dict()
        ),
        encoding="utf-8",
    )

    cfg = SupervisorConfig(
        full_pass_interval_seconds=999,
        active_cooldown_seconds=0,
        max_runtime_minutes=999,
    )
    app = FakeApp(tmp_path, results=[], supervisor_cfg=cfg)
    app._sessions_dir = sessions

    def _remove_sidecar_and_drain(limit: Any = None, *, merge: Any = None) -> CommandResult:
        sidecar.unlink(missing_ok=True)
        return _drained_result()

    app.loop = _remove_sidecar_and_drain

    result = run_supervised(
        app,
        sleep=FakeClock().sleep,
        clock=FakeClock().monotonic,
        max_passes=2,
    )
    assert result.ok is True
    assert not sidecar.exists()


def test_pass_summary_reports_zero_merged_for_all_failed_attempts(
    tmp_path: Path, capsys: Any
) -> None:
    app = FakeApp(tmp_path, [_active_result(merge_failed=3, open_prs=3)])
    fc = FakeClock(auto_advance=1.0)
    run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=1)

    out = capsys.readouterr().out
    assert "merged 0/3" in out
    assert "merged 3" not in out.replace("merged 0/3", "")


def test_pass_summary_reports_plain_count_when_all_attempts_succeed(
    tmp_path: Path, capsys: Any
) -> None:
    app = FakeApp(tmp_path, [_active_result(merged=2)])
    fc = FakeClock(auto_advance=1.0)
    run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=1)

    out = capsys.readouterr().out
    assert "merged 2" in out
    assert "merged 2/2" not in out


def test_pass_summary_reports_warnings_count(tmp_path: Path, capsys: Any) -> None:
    app = FakeApp(
        tmp_path,
        [_active_result(warnings=["PR #456 approved but unmergeable for 3 passes"])],
    )
    fc = FakeClock(auto_advance=1.0)
    run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=1)

    out = capsys.readouterr().out
    assert "warnings 1" in out


def test_run_supervised_ensures_labels_once_at_startup(tmp_path: Path) -> None:
    app = FakeApp(tmp_path, [_drained_result(), _drained_result()])
    fc = FakeClock()
    run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=2)

    assert app.ensure_labels_calls == 1


def test_run_supervised_ensure_labels_failure_does_not_block(tmp_path: Path) -> None:
    app = FakeApp(tmp_path, [_drained_result()])
    ensure_calls: list[int] = []

    def _raising_ensure() -> CommandResult:
        ensure_calls.append(1)
        raise RuntimeError("boom")

    app.ensure_labels = _raising_ensure  # type: ignore[assignment]
    fc = FakeClock()

    result = run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=1)
    assert result.ok is True
    assert ensure_calls == [1], ensure_calls


def test_run_supervised_exits_when_drained_first_pass(tmp_path: Path) -> None:
    app = FakeApp(tmp_path, [_drained_result()])
    fc = FakeClock()
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_passes=5,
    )
    assert result.ok is True
    assert app._call_count == 1


def test_run_supervised_records_ci_fleet_provenance(tmp_path: Path) -> None:
    app = FakeApp(tmp_path, [_drained_result()])
    fc = FakeClock()
    result = run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=1)
    assert result.ok is True

    rows = query_events(app.paths.state_file, kind="ci_fleet_provenance")
    assert rows is not None, "no events.db reader -- the event was not recorded"
    assert len(rows) == 1, f"expected exactly one ci_fleet_provenance event, got {len(rows)}"
    payload = rows[0]["payload"]
    assert payload["ci_fleet_file"] is not None
    for key in (
        "ci_fleet_file",
        "sibling_root",
        "sibling_head",
        "sibling_branch",
        "sibling_dirty",
        "error",
    ):
        assert key in payload, f"missing field {key!r} in ci_fleet_provenance payload"


def test_run_supervised_infill_freed_slot_triggers_prompt_pass(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    sidecar = sessions_dir / "issue-1.json"
    sidecar.write_text("{}", encoding="utf-8")

    cfg = SupervisorConfig(
        poll_interval_seconds=5,
        full_pass_interval_seconds=100_000,
        active_cooldown_seconds=9,
    )
    results = [
        _active_result(open_prs=1),
        _active_result(dispatched=1),
    ]
    app = FakeApp(tmp_path, results, supervisor_cfg=cfg)
    app._sessions_dir = sessions_dir

    fc = FakeClock(auto_advance=1.0)

    def sleeping(seconds: float) -> None:
        fc.sleep(seconds)
        if len(fc.sleep_calls) == 1 and sidecar.exists():
            sidecar.unlink()
        assert len(fc.sleep_calls) <= 2, (
            "pass 2 should have fired after exactly one poll interval via "
            "has_delta(); the fallback timer is set far out of reach so "
            "further sleeps mean delta detection did not fire it"
        )

    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=sleeping,
        max_passes=2,
    )
    assert result.ok is True
    assert app._call_count == 2
    assert fc.sleep_calls == [5.0, 9.0]


def test_run_supervised_verdict_file_triggers_pass_while_live_zero(tmp_path: Path) -> None:
    prs_dir = tmp_path / ".var" / "charlie-work" / "prs"
    prs_dir.mkdir(parents=True, exist_ok=True)
    pr_dir = prs_dir / "pr-456"
    pr_dir.mkdir()

    cfg = SupervisorConfig(
        poll_interval_seconds=5,
        full_pass_interval_seconds=100_000,
        active_cooldown_seconds=9,
    )
    results = [
        _active_result(open_prs=1),
        _active_result(merged=1),
    ]
    app = FakeApp(tmp_path, results, supervisor_cfg=cfg)

    fc = FakeClock(auto_advance=1.0)

    def sleeping(seconds: float) -> None:
        fc.sleep(seconds)
        if len(fc.sleep_calls) == 1:
            verdict = pr_dir / "review-decision.json"
            verdict.write_text('{"decision": "approved"}', encoding="utf-8")
        assert len(fc.sleep_calls) <= 2, (
            "pass 2 should have fired after exactly one poll interval via "
            "has_delta(); the fallback timer is set far out of reach so "
            "further sleeps mean delta detection did not fire it"
        )

    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=sleeping,
        max_passes=2,
    )
    assert result.ok is True
    assert app._call_count == 2
    assert fc.sleep_calls == [5.0, 9.0]


def test_run_supervised_fallback_timer_fires_with_no_delta(tmp_path: Path) -> None:
    cfg = SupervisorConfig(
        full_pass_interval_seconds=10,
        poll_interval_seconds=5,
        active_cooldown_seconds=5,
    )
    results = [_active_result(open_prs=1), _drained_result()]
    app = FakeApp(tmp_path, results, supervisor_cfg=cfg)

    fc = FakeClock(mono=0.0, auto_advance=0.0)

    def sleeping(seconds: float) -> None:
        fc.sleep(seconds)
        if len(fc.sleep_calls) == 1:
            fc.advance(cfg.full_pass_interval_seconds)

    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=sleeping,
        max_passes=5,
    )
    assert result.ok is True
    assert app._call_count == 2


def test_run_supervised_active_cooldown_sleep_after_dispatch(tmp_path: Path) -> None:
    cfg = SupervisorConfig(
        poll_interval_seconds=20,
        active_cooldown_seconds=7,
        full_pass_interval_seconds=300,
    )
    results = [_active_result(dispatched=1), _drained_result()]
    app = FakeApp(tmp_path, results, supervisor_cfg=cfg)

    fc = FakeClock(auto_advance=1.0)
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_passes=5,
    )
    assert result.ok is True
    assert fc.sleep_calls[0] == 7.0


def test_run_supervised_poll_interval_sleep_when_idle(tmp_path: Path) -> None:
    cfg = SupervisorConfig(
        poll_interval_seconds=15,
        active_cooldown_seconds=7,
        full_pass_interval_seconds=300,
    )
    results = [_active_result(open_prs=1), _drained_result()]
    app = FakeApp(tmp_path, results, supervisor_cfg=cfg)

    fc = FakeClock(auto_advance=1.0)
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_passes=5,
    )
    assert result.ok is True
    assert fc.sleep_calls[0] == 15.0


def test_run_supervised_max_passes_exits(tmp_path: Path) -> None:
    results = [_active_result(open_prs=1)] * 10
    app = FakeApp(tmp_path, results)
    fc = FakeClock(auto_advance=1.0)
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_passes=3,
    )
    assert result.ok is True
    assert app._call_count == 3


def test_run_supervised_max_runtime_exits(tmp_path: Path) -> None:
    results = [_active_result(open_prs=1)] * 100
    app = FakeApp(tmp_path, results)

    fc = FakeClock(mono=0.0, auto_advance=70.0)
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_runtime_override=1,
        max_passes=100,
    )
    assert result.ok is True
    assert app._call_count < 100


def test_run_supervised_keyboard_interrupt_returns_ok(tmp_path: Path) -> None:
    call_count = [0]

    class InterruptApp(FakeApp):
        def loop(self, limit: Any = None, *, merge: Any = None) -> CommandResult:
            call_count[0] += 1
            if call_count[0] >= 2:
                raise KeyboardInterrupt
            return _active_result(open_prs=1)

    app = InterruptApp(tmp_path, [])
    fc = FakeClock(auto_advance=1.0)
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_passes=10,
    )
    assert result.ok is True
    assert "supervised loop complete" in result.message


def test_run_supervised_exception_returns_ok_false_and_releases_lock(tmp_path: Path) -> None:
    call_count = [0]

    class RaisingApp(FakeApp):
        def loop(self, limit: Any = None, *, merge: Any = None) -> CommandResult:
            call_count[0] += 1
            if call_count[0] >= 2:
                raise RuntimeError("boom")
            return _active_result(open_prs=1)

    app = RaisingApp(tmp_path, [])
    fc = FakeClock(auto_advance=1.0)
    result = run_supervised(
        app,
        clock=fc.monotonic,
        sleep=fc.sleep,
        max_passes=10,
    )
    assert result.ok is False
    assert "pass 2" in result.message
    assert "boom" in result.message

    lock_path = app.paths.root / "supervisor.lock"
    lock = try_acquire_supervisor_lock(lock_path)
    assert lock is not None, "lock should be released after an aborted pass"
    lock.release()


def test_try_acquire_supervisor_lock_zero_byte_existing_file_succeeds(tmp_path: Path) -> None:
    lock_path = tmp_path / "supervisor.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")
    assert lock_path.stat().st_size == 0

    lock = try_acquire_supervisor_lock(lock_path)
    assert lock is not None, "0-byte pre-existing lock file should still be acquirable"
    lock.release()


def test_run_supervised_second_instance_lock_returns_false(tmp_path: Path) -> None:
    app = FakeApp(tmp_path, [_drained_result()])

    lock_path = app.paths.root / "supervisor.lock"
    lock = try_acquire_supervisor_lock(lock_path)
    assert lock is not None, "pre-requisite: should acquire lock in test setup"

    try:
        result = run_supervised(app, max_passes=1)
        assert result.ok is False
        assert "supervisor already running" in result.message
    finally:
        lock.release()


def test_run_supervised_lock_released_after_run(tmp_path: Path) -> None:
    app = FakeApp(tmp_path, [_drained_result()])
    fc = FakeClock(auto_advance=0.0)
    result1 = run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=5)
    assert result1.ok is True

    lock_path = app.paths.root / "supervisor.lock"
    lock = try_acquire_supervisor_lock(lock_path)
    assert lock is not None, "lock should be free after run_supervised exits"
    lock.release()


def test_run_supervised_summary_uses_fleet_live_count(tmp_path: Path, capfd: Any) -> None:
    result = CommandResult(
        True,
        "loop complete",
        {
            "dispatch": {
                "selected_count": 0,
                "fleet_live_session_count": 2,
                "live_session_count": 1,
            },
            "dispatch_rework": {"selected_count": 0},
            "merges": [],
            "reviews": [],
            "errors": [],
            "open_tracked_prs": 0,
            "skipped_reviews": 0,
        },
    )
    app = FakeApp(tmp_path, [result])
    fc = FakeClock(auto_advance=0.0)
    run_supervised(app, clock=fc.monotonic, sleep=fc.sleep, max_passes=1)

    out = capfd.readouterr().out
    assert "live ~2" in out, "summary should report fleet-wide live count"
    assert "live ~1" not in out, (
        "summary should not report local snapshot count when fleet count is available"
    )
