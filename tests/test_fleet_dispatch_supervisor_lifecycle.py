from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from _fleet_dispatch_fixtures import (
    SUPERVISOR_BEAT_AT,
    SUPERVISOR_STARTED_AT,
    _drained_fleet_result,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from charlie_work.config import (
    FleetSupervisorConfig,
    OrchestratorConfig,
    SupervisorConfig,
)
from charlie_work.fleet_dispatch import (
    _emit_fleet_transition,
    run_fleet_supervise,
)
from charlie_work.host.fakes import FakeClock
from charlie_work.notify import AttentionEntry
from charlie_work.supervise import SelfDeployResult, orchestrator_root


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_abnormal_exit_alerts_when_notify_enabled(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """An abnormal (non-zero) exit routes to the attention digest when notify is on."""
    mocks = _patch_self_deploy_for_fleet_tests
    mocks["is_exit_alertable"].return_value = True
    notify_config = MagicMock()
    notify_config.enabled = True
    mock_load_config.return_value = OrchestratorConfig(notify=notify_config)
    mock_fleet_loop.side_effect = RuntimeError("boom")

    with patch("charlie_work.fleet_dispatch._emit_fleet_transition") as mock_emit:
        run_fleet_supervise(max_passes=3)

    fleet_supervisor_calls = [
        call
        for call in mock_emit.call_args_list
        if call.args[1].adapter_kind == "fleet-supervisor"
    ]
    assert len(fleet_supervisor_calls) == 1
    entry = fleet_supervisor_calls[0].args[1]
    assert entry.adapter_kind == "fleet-supervisor"
    assert entry.health == "ERROR"
    assert fleet_supervisor_calls[0].kwargs.get("persistent") is False


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_clean_exit_does_not_alert(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A clean (exit_code=0) exit never reaches the attention digest."""
    notify_config = MagicMock()
    notify_config.enabled = True
    mock_load_config.return_value = OrchestratorConfig(notify=notify_config)
    mock_fleet_loop.return_value = _drained_fleet_result()

    with patch("charlie_work.fleet_dispatch._emit_fleet_transition") as mock_emit:
        fc = FakeClock(auto_advance=1.0)
        run_fleet_supervise(max_passes=1, clock=fc.monotonic, sleep=fc.sleep)

    fleet_supervisor_calls = [
        call
        for call in mock_emit.call_args_list
        if call.args[1].adapter_kind == "fleet-supervisor"
    ]
    assert fleet_supervisor_calls == []


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_detects_and_records_prior_abnormal_exit(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A prior abnormal exit is detected and recorded before the new supervisor starts."""
    mocks = _patch_self_deploy_for_fleet_tests
    mocks["detect_prior_abnormal_exit"].return_value = {
        "prior_pid": 4242,
        "prior_started_at": SUPERVISOR_STARTED_AT,
        "prior_last_beat_at": SUPERVISOR_BEAT_AT,
        "prior_pass_number": 9,
        "uptime_seconds": 2609.0,
    }
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1)
    )
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(max_passes=1, clock=fc.monotonic, sleep=fc.sleep)

    mocks["detect_prior_abnormal_exit"].assert_called_once()
    mocks["record_prior_abnormal_exit"].assert_called_once()
    prior_arg = mocks["record_prior_abnormal_exit"].call_args.args[1]
    assert prior_arg["prior_pid"] == 4242
    mocks["record_supervisor_started"].assert_called_once()


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_does_not_record_when_lock_held(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A second invocation rejected by the lock records no lifecycle events."""
    mocks = _patch_self_deploy_for_fleet_tests
    mock_lock.return_value = None
    mock_load_config.return_value = OrchestratorConfig()

    result = run_fleet_supervise()

    assert result.ok is False
    mocks["record_supervisor_started"].assert_not_called()
    mocks["record_supervisor_exit"].assert_not_called()


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_head_drift_exit_reason(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A HEAD-drift restart records reason=head_drift_restart with exit_code=0."""
    from charlie_work.fleet_dispatch import WatchdogProbe

    mocks = _patch_self_deploy_for_fleet_tests
    mock_probe.return_value = WatchdogProbe(armed=None, detail="not probed (mocked)")
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1)
    )
    mock_fleet_loop.return_value = _drained_fleet_result()
    with patch("charlie_work.fleet_dispatch.read_head_sha") as mock_head:
        mock_head.side_effect = ["aaa", "bbb"]
        fc = FakeClock(auto_advance=1.0)
        result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    mocks["record_supervisor_exit"].assert_called_once()
    exit_kwargs = mocks["record_supervisor_exit"].call_args.kwargs
    assert exit_kwargs["exit_code"] == 0
    assert exit_kwargs["reason"] == "head_drift_restart"


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_keyboard_interrupt_reason(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """Ctrl+C records reason=keyboard_interrupt with exit_code=0."""
    mocks = _patch_self_deploy_for_fleet_tests
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1)
    )
    mock_fleet_loop.side_effect = [_drained_fleet_result(), KeyboardInterrupt]

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    mocks["record_supervisor_exit"].assert_called_once()
    exit_kwargs = mocks["record_supervisor_exit"].call_args.kwargs
    assert exit_kwargs["exit_code"] == 0
    assert exit_kwargs["reason"] == "keyboard_interrupt"


def test_supervisor_lifecycle_persistent_errors_are_deduped(tmp_path: Path) -> None:
    notify_config = MagicMock()
    notify_config.enabled = True
    entry = AttentionEntry(
        issue_number=-1,
        adapter_kind="self-deploy",
        health="ERROR",
        previous_health=None,
        last_log_line="self-deploy failed",
        pid=None,
    )

    fleet_dir = str(tmp_path / "fleet-persist")
    with patch("charlie_work.fleet_dispatch.emit_digest") as mock_emit:
        _emit_fleet_transition(notify_config, entry, fleet_dir)
        _emit_fleet_transition(notify_config, entry, fleet_dir)

    assert mock_emit.call_count == 1


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_prior_exit_alerts_when_notify_enabled(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A detected prior abnormal exit routes to the attention digest when notify is on."""
    mocks = _patch_self_deploy_for_fleet_tests
    mocks["detect_prior_abnormal_exit"].return_value = {
        "prior_pid": 4242,
        "prior_started_at": SUPERVISOR_STARTED_AT,
        "prior_last_beat_at": SUPERVISOR_BEAT_AT,
        "prior_pass_number": 9,
        "uptime_seconds": 2609.0,
    }
    notify_config = MagicMock()
    notify_config.enabled = True
    mock_load_config.return_value = OrchestratorConfig(notify=notify_config)
    mock_fleet_loop.return_value = _drained_fleet_result()

    with patch("charlie_work.fleet_dispatch._emit_fleet_transition") as mock_emit:
        fc = FakeClock(auto_advance=1.0)
        run_fleet_supervise(max_passes=1, clock=fc.monotonic, sleep=fc.sleep)

    prior_emit = [
        call
        for call in mock_emit.call_args_list
        if call.args[1].last_log_line and "prior supervisor" in call.args[1].last_log_line
    ]
    assert prior_emit, "prior abnormal exit did not reach the attention digest"
    assert prior_emit[0].args[1].health == "ERROR"
    assert prior_emit[0].kwargs.get("persistent") is False


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_records_nonzero_exit_on_exception(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """An uncaught exception records supervisor_exited with exit_code=1."""
    mocks = _patch_self_deploy_for_fleet_tests
    mock_load_config.return_value = OrchestratorConfig()
    mock_fleet_loop.side_effect = RuntimeError("boom")

    result = run_fleet_supervise(max_passes=3)

    assert result.ok is False
    mocks["record_supervisor_exit"].assert_called_once()
    exit_kwargs = mocks["record_supervisor_exit"].call_args.kwargs
    assert exit_kwargs["exit_code"] == 1
    assert exit_kwargs["reason"] == "exception"


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_records_started_and_clean_exit(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A run stopped by max_passes emits supervisor_started once and supervisor_exited with exit_code=0."""
    mocks = _patch_self_deploy_for_fleet_tests
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1)
    )
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=2, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    mocks["record_supervisor_started"].assert_called_once()
    start_kwargs = mocks["record_supervisor_started"].call_args.kwargs
    assert start_kwargs["max_pass_runtime_seconds"] == 1800
    mocks["record_supervisor_exit"].assert_called_once()
    exit_kwargs = mocks["record_supervisor_exit"].call_args.kwargs
    assert exit_kwargs["exit_code"] == 0
    assert exit_kwargs["reason"] == "max_passes"
    assert mocks["update_supervisor_heartbeat"].call_count >= 2


def test_supervisor_lifecycle_repeated_errors_are_not_deduped(tmp_path: Path) -> None:
    notify_config = MagicMock()
    notify_config.enabled = True
    entry = AttentionEntry(
        issue_number=-1,
        adapter_kind="fleet-supervisor",
        health="ERROR",
        previous_health=None,
        last_log_line="prior supervisor terminated without an exit event",
        pid=4242,
    )

    fleet_dir = str(tmp_path / "fleet")
    with patch("charlie_work.fleet_dispatch.emit_digest") as mock_emit:
        _emit_fleet_transition(notify_config, entry, fleet_dir, persistent=False)
        _emit_fleet_transition(notify_config, entry, fleet_dir, persistent=False)

    assert mock_emit.call_count == 2


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervisor_lifecycle_self_deploy_head_move_reason(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """A self-deploy HEAD move records reason=self_deploy_head_moved with exit_code=0."""
    from charlie_work.fleet_dispatch import WatchdogProbe

    mocks = _patch_self_deploy_for_fleet_tests
    mock_probe.return_value = WatchdogProbe(armed=None, detail="not probed (mocked)")
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1)
    )
    mock_fleet_loop.return_value = _drained_fleet_result()
    with patch(
        "charlie_work.fleet_dispatch.self_deploy",
        return_value=SelfDeployResult(
            ok=True,
            pulled=True,
            changed=True,
            synced=False,
            head_changed=True,
            from_sha="aaa",
            to_sha="bbb",
            message="moved",
        ),
    ):
        fc = FakeClock(auto_advance=1.0)
        result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    mocks["record_supervisor_exit"].assert_called_once()
    exit_kwargs = mocks["record_supervisor_exit"].call_args.kwargs
    assert exit_kwargs["exit_code"] == 0
    assert exit_kwargs["reason"] == "self_deploy_head_moved"


@patch("charlie_work.fleet_dispatch.detect_wedge_kill_loop")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_wires_fleet_supervisor_knobs(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_wedge: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """Issue #1978 regression: every fleet-only knob the supervisor reads off
    ``config.fleet_supervisor`` must reach its consumer -- a revert to the
    ``supervisor.`` spellings (which now carry only dataclass defaults) must
    fail this test rather than silently dispatch with the defaults."""
    mocks = _patch_self_deploy_for_fleet_tests
    mock_wedge.return_value = None
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1),
        fleet_supervisor=FleetSupervisorConfig(
            max_pass_runtime_seconds=42,
            self_deploy_failure_alarm=7,
            self_deploy_pull_ci_fleet=True,
            wedge_kill_loop_alarm=9,
            reap_sweep_interval_seconds=0,
        ),
    )
    mock_fleet_loop.return_value = _drained_fleet_result()
    deploy_mock = MagicMock(
        return_value=SelfDeployResult(
            ok=True, pulled=False, changed=False, synced=False, message="test no-op"
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(
        max_passes=1,
        fleet_dir_override=str(tmp_path / "fleet"),
        clock=fc.monotonic,
        sleep=fc.sleep,
    )

    assert result.ok is True
    deploy_kwargs = deploy_mock.call_args.kwargs
    assert deploy_kwargs["failure_alarm_threshold"] == 7
    assert deploy_kwargs["pull_ci_fleet"] is True
    assert mock_wedge.call_args.kwargs["threshold"] == 9
    start_kwargs = mocks["record_supervisor_started"].call_args.kwargs
    assert start_kwargs["max_pass_runtime_seconds"] == 42
    assert start_kwargs["wedge_kill_loop_alarm"] == 9
    assert mock_fleet_loop.call_args.kwargs["deadline_seconds"] == 42


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_supervise_stamps_orchestrator_root_on_start_and_every_beat(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """Issue #2475 regression: both lifecycle writers get ``orchestrator_root``."""
    mocks = _patch_self_deploy_for_fleet_tests
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(poll_interval_seconds=5, full_pass_interval_seconds=1)
    )
    mock_fleet_loop.return_value = _drained_fleet_result()

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=2, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    expected = str(orchestrator_root())
    start_kwargs = mocks["record_supervisor_started"].call_args.kwargs
    assert start_kwargs["orchestrator_root"] == expected
    beats = mocks["update_supervisor_heartbeat"].call_args_list
    assert beats, "heartbeat was never updated"
    for call in beats:
        assert call.kwargs["orchestrator_root"] == expected
