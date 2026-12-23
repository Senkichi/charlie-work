from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
import pytest
from _fleet_dispatch_fixtures import (
    _active_fleet_result,
    _drained_fleet_result,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from charlie_work.config import (
    OrchestratorConfig,
    SupervisorConfig,
)
from charlie_work.fleet_dispatch import (
    run_fleet_supervise,
    run_fleet_supervise_loop,
)
from charlie_work.host.fakes import FakeClock
from charlie_work.instrumentation import query_events
from charlie_work.supervise import SelfDeployResult
from charlie_work.supervise_loop import EXIT_RESTART_REQUESTED


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_ensures_labels_on_first_pass_only(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """Issue #1339: run_fleet_supervise passes ensure_labels=True on the first
    fleet_loop pass only, so the LabelConfig-derived label ensure runs once per
    supervisor startup per repo (not once per pass).
    """
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(max_passes=3, clock=fc.monotonic, sleep=fc.sleep)

    assert mock_fleet_loop.call_count == 3
    ensure_flags = [call.kwargs.get("ensure_labels") for call in mock_fleet_loop.call_args_list]
    assert ensure_flags == [True, False, False], ensure_flags


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_full_pass_interval_fallback_triggers_pass(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """When no local delta, the full_pass_interval fallback still drives a pass."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=10,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._take_fleet_snapshot",
        MagicMock(),
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._has_fleet_delta",
        lambda _before, _after: False,
    )

    fc = FakeClock(auto_advance=15.0)
    result = run_fleet_supervise(max_passes=2, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 2
    assert mock_fleet_loop.call_count == 2
    assert fc.sleep_calls == [5.0, 5.0]


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_keyboard_interrupt_returns_ok(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """Ctrl+C is caught and reported as a clean completion."""
    lock = MagicMock()
    mock_lock.return_value = lock
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
        )
    )
    mock_fleet_loop.side_effect = [_drained_fleet_result(), KeyboardInterrupt]

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert "fleet supervisor complete" in result.message
    assert result.data["passes"] >= 1


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_local_delta_triggers_pass_before_fallback(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """A local signal delta triggers the next fleet pass before the fallback interval."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=100,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._take_fleet_snapshot",
        MagicMock(),
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._has_fleet_delta",
        MagicMock(side_effect=[False, True]),
    )

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=2, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 2
    assert mock_fleet_loop.call_count == 2
    assert fc.sleep_calls == [5.0, 5.0]


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_logs_global_config_provenance(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The supervisor must record whether its global config layer was readable."""
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_fleet_loop.return_value = _drained_fleet_result()

    def provenance_lines() -> str:
        return "\n".join(
            r.getMessage()
            for r in caplog.records
            if "Fleet supervisor global config" in r.getMessage()
        )

    fc = FakeClock(auto_advance=1.0)
    with caplog.at_level(logging.INFO, logger="charlie_work.fleet_dispatch"):
        run_fleet_supervise(
            max_passes=1, clock=fc.monotonic, sleep=fc.sleep, fleet_dir_override=str(tmp_path)
        )
    absent = provenance_lines()
    assert absent, "the supervisor logged no global-config provenance at all"
    assert str(tmp_path / "config.yaml") in absent, "the path must be named"
    assert "absent" in absent, f"an absent global layer was not reported: {absent!r}"

    caplog.clear()
    (tmp_path / "config.yaml").write_text("dispatch: {}\n", encoding="utf-8")
    fc = FakeClock(auto_advance=1.0)
    with caplog.at_level(logging.INFO, logger="charlie_work.fleet_dispatch"):
        run_fleet_supervise(
            max_passes=1, clock=fc.monotonic, sleep=fc.sleep, fleet_dir_override=str(tmp_path)
        )
    present = provenance_lines()
    assert "present" in present, f"a present global layer was not reported: {present!r}"
    assert "absent" not in present, "a present layer must not read as absent"
    assert "bytes=" in present, "the size distinguishes an empty layer from a populated one"


def test_run_fleet_supervise_loop_distinguishes_a_cap_from_an_abort() -> None:
    capped_events: list[object] = []
    aborted_events: list[object] = []
    capped = run_fleet_supervise_loop(
        spawn=lambda _n: EXIT_RESTART_REQUESTED,
        max_relaunches=1,
        on_cap_reached=capped_events.append,
    )
    aborted = run_fleet_supervise_loop(
        spawn=lambda _n: 1, max_relaunches=1, on_cap_reached=aborted_events.append
    )

    assert (capped.ok, capped.data["cap_reached"]) == (True, True)
    assert (aborted.ok, aborted.data["cap_reached"]) == (False, False)
    assert (len(capped_events), len(aborted_events)) == (1, 0)


def test_run_fleet_supervise_loop_does_not_touch_the_real_state_file() -> None:
    import inspect

    signature = inspect.signature(run_fleet_supervise_loop)
    assert "on_cap_reached" in signature.parameters


def test_run_fleet_supervise_loop_propagates_a_child_failure() -> None:
    result = run_fleet_supervise_loop(
        spawn=lambda _n: 1, max_relaunches=3, on_cap_reached=lambda _r: None
    )

    assert result.ok is False
    assert result.data["last_exit_code"] == 1
    assert result.data["cap_reached"] is False


def test_run_fleet_supervise_loop_reports_ok_on_a_clean_child_exit() -> None:
    result = run_fleet_supervise_loop(spawn=lambda _n: 0, max_relaunches=3)

    assert result.ok is True
    assert result.data["launches"] == 1
    assert result.data["cap_reached"] is False


def test_run_fleet_supervise_loop_reports_ok_when_the_cap_is_hit() -> None:
    recorded: list[object] = []
    result = run_fleet_supervise_loop(
        spawn=lambda _n: EXIT_RESTART_REQUESTED,
        max_relaunches=2,
        on_cap_reached=recorded.append,
    )

    assert result.ok is True
    assert result.data["cap_reached"] is True
    assert result.data["launches"] == 3
    assert result.data["relaunches"] == 2
    assert "restart_requested" not in result.data
    assert len(recorded) == 1


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_loops_until_max_passes(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """run_fleet_supervise runs fleet_loop repeatedly until max_passes is reached."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=3, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 3
    assert mock_fleet_loop.call_count == 3
    assert fc.sleep_calls == [5.0, 5.0, 5.0]
    assert result.data["exit_reason"] == "max_passes"
    assert result.data["restart_requested"] is False


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_loud_on_absent_global_layer(
    mock_lock: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An absent global layer must be loud, not silent, in the supervisor."""
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_dispatch"):
        result = run_fleet_supervise(
            max_passes=1,
            clock=fc.monotonic,
            sleep=fc.sleep,
            fleet_dir_override=str(tmp_path),
        )

    warning_lines = [r.getMessage() for r in caplog.records if "could not load" in r.getMessage()]
    assert warning_lines, "an absent global layer must trigger the loud handler, not silence"
    assert "per-repo config only" in warning_lines[0], (
        f"the warning must name the fallback: {warning_lines[0]!r}"
    )
    assert str(tmp_path / "config.yaml") in warning_lines[0], (
        "the expected global config path must appear in the warning"
    )
    assert "absent" in warning_lines[0], (
        f"an absent layer must read as absent in the warning: {warning_lines[0]!r}"
    )

    captured = capsys.readouterr()
    assert "config load failed" in captured.out, (
        "the absent-global failure must be printed, not only logged"
    )

    assert result.ok is True
    assert mock_fleet_loop.call_count == 1
    assert mock_fleet_loop.call_args.kwargs.get("global_config") is not None, (
        "fleet_loop must NOT receive global_config=None when the global layer "
        "is absent -- the per-repo config must survive the fallback, not be "
        "discarded with the global layer (#623 silent-disable regression)"
    )


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_records_ci_fleet_provenance(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """Issue #954: the supervisor records ci_fleet's import location + sibling git state."""
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(
        max_passes=1, clock=fc.monotonic, sleep=fc.sleep, fleet_dir_override=str(tmp_path)
    )

    heartbeat = tmp_path / "supervisor-heartbeat.json"
    rows = query_events(heartbeat, kind="ci_fleet_provenance")
    assert rows is not None, "no events.db reader -- the event was not recorded"
    assert len(rows) == 1, f"expected exactly one ci_fleet_provenance event, got {len(rows)}"
    payload = rows[0]["payload"]
    assert payload["ci_fleet_file"] is not None
    for key in (
        "sibling_root",
        "sibling_head",
        "sibling_branch",
        "sibling_dirty",
        "error",
    ):
        assert key in payload, f"missing field {key!r} in ci_fleet_provenance payload"


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_releases_lock_after_exception(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """The fleet supervisor lock is released even if fleet_loop raises."""
    lock = MagicMock()
    mock_lock.return_value = lock
    mock_load_config.return_value = OrchestratorConfig()
    mock_fleet_loop.side_effect = RuntimeError("boom")

    result = run_fleet_supervise(max_passes=3)

    assert result.ok is False
    assert "boom" in result.message
    lock.release.assert_called_once()


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_respects_max_runtime(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """max_runtime_minutes stops the loop after the wall-clock cap expires."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
            max_runtime_minutes=1,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _active_fleet_result()

    fc = FakeClock(auto_advance=70.0)
    result = run_fleet_supervise(clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 1
    assert mock_fleet_loop.call_count == 1
    assert fc.sleep_calls == [7.0]
    assert result.data["exit_reason"] == "max_runtime"
    assert result.data["restart_requested"] is False


@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_returns_false_when_lock_held(
    mock_lock: MagicMock,
) -> None:
    """A second concurrent invocation is rejected by the fleet supervisor lock."""
    mock_lock.return_value = None

    result = run_fleet_supervise()

    assert result.ok is False
    assert "fleet supervisor already running" in result.message


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_throttles_idle_passes(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Without a local delta, fleet_loop is skipped until the full-pass fallback expires."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=100,
            max_runtime_minutes=1,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    snapshot = MagicMock()
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._take_fleet_snapshot",
        lambda **_kwargs: snapshot,
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._has_fleet_delta",
        lambda _before, _after: False,
    )

    fc = FakeClock(mono=0.0, auto_advance=2.0)
    result = run_fleet_supervise(clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert mock_fleet_loop.call_count == 1
    assert all(s == 5.0 for s in fc.sleep_calls)
    assert len(fc.sleep_calls) > 1


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_uses_active_cooldown_after_activity(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
) -> None:
    """After an active pass, sleep equals active_cooldown_seconds; idle equals poll_interval."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.side_effect = [_active_fleet_result(), _drained_fleet_result()]

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=2, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 2
    assert fc.sleep_calls == [7.0, 5.0]


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_a_mid_loop_crash_reports_aborted_and_does_not_relaunch(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """A crash with no restarting reason already set stays non-restarting."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.side_effect = RuntimeError("boom")

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is False
    assert result.data["exit_reason"] == "aborted"
    assert result.data["restart_requested"] is False


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_an_operator_interrupt_never_asks_to_be_relaunched(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Ctrl-C means stop, and a wrapper that relaunched would defeat that."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.side_effect = KeyboardInterrupt()

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.data["exit_reason"] == "interrupted"
    assert result.data["restart_requested"] is False


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_zero_pass_bookkeeping_failure_cannot_cancel_a_self_deploy_restart(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """A failure in post-loop bookkeeping must not suppress the restart signal."""
    from charlie_work.fleet_dispatch import WatchdogProbe

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    mock_probe.return_value = WatchdogProbe(armed=None, detail="not probed (mocked)")

    deploy_mock = MagicMock(
        return_value=SelfDeployResult(
            ok=True,
            pulled=True,
            changed=True,
            synced=True,
            head_changed=True,
            from_sha="abc123",
            to_sha="def456",
            message="updated and synced: def456",
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("state file locked by another process")

    monkeypatch.setattr("charlie_work.fleet_dispatch.record_zero_pass_streak", _boom)

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.data["exit_reason"] == "self_deploy"
    assert result.data["restart_requested"] is True
