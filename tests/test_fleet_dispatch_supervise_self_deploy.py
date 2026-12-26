from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from _fleet_dispatch_fixtures import (
    _drained_fleet_result,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from charlie_work.config import (
    OrchestratorConfig,
    SupervisorConfig,
)
from charlie_work.fleet_dispatch import run_fleet_supervise
from charlie_work.host.fakes import FakeClock
from charlie_work.instrumentation import query_events
from charlie_work.supervise import SelfDeployResult


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_self_deploys_before_each_pass(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """The fleet supervisor calls self_deploy before every fleet_loop pass."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    deploy_mock = MagicMock(
        return_value=SelfDeployResult(
            ok=True,
            pulled=True,
            changed=True,
            synced=False,
            from_sha="abc123",
            to_sha="abc123",
            message="already up to date",
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=3, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 3
    assert mock_fleet_loop.call_count == 3
    assert deploy_mock.call_count == 3


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_restarts_when_self_deploy_moves_head(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """A pull that actually moves HEAD exits the loop instead of continuing."""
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

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 1
    assert deploy_mock.call_count == 1
    assert mock_fleet_loop.call_count == 0
    assert result.data["exit_reason"] == "self_deploy"
    assert result.data["restart_requested"] is True


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_does_not_restart_when_already_up_to_date(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """No new commits (from_sha == to_sha) must not trigger a restart-exit."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    deploy_mock = MagicMock(
        return_value=SelfDeployResult(
            ok=True,
            pulled=True,
            changed=False,
            synced=False,
            from_sha="abc123",
            to_sha="abc123",
            message="already up to date",
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=3, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 3
    assert mock_fleet_loop.call_count == 3


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_does_not_restart_on_deferred_sync_with_unmoved_head(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Regression guard for the total-fleet-outage bug (issue root cause)."""
    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        )
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()

    deploy_mock = MagicMock(
        return_value=SelfDeployResult(
            ok=True,
            pulled=True,
            changed=True,
            synced=False,
            head_changed=False,
            from_sha="abc123",
            to_sha="def456",
            message="sync deferred: 2 runners active",
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=3, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 3
    assert deploy_mock.call_count == 3
    assert mock_fleet_loop.call_count == 3


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_restarts_on_external_head_drift(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """HEAD moved externally (operator pull, another process) triggers restart."""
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
            changed=False,
            synced=False,
            from_sha="def456",
            to_sha="def456",
            message="already up to date",
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    sha_sequence = iter(["abc123", "def456", "def456"])
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.read_head_sha",
        lambda _root: next(sha_sequence),
    )

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(max_passes=5, clock=fc.monotonic, sleep=fc.sleep)

    assert result.ok is True
    assert result.data["passes"] == 1
    assert deploy_mock.call_count == 1
    assert mock_fleet_loop.call_count == 0
    assert result.data["exit_reason"] == "head_drift"
    assert result.data["restart_requested"] is True


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_alerts_when_watchdog_disabled_on_head_drift(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """A HEAD-drift restart with the watchdog disabled alerts + records an event."""
    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import WatchdogProbe

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5, full_pass_interval_seconds=1, active_cooldown_seconds=7
        ),
        notify=NotifyConfig(enabled=True, sink="file"),
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.self_deploy",
        lambda _repo_root, **_kwargs: SelfDeployResult(
            ok=True,
            pulled=True,
            changed=False,
            synced=False,
            from_sha="def456",
            to_sha="def456",
            message="already up to date",
        ),
    )
    sha_sequence = iter(["abc123", "def456", "def456"])
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.read_head_sha", lambda _root: next(sha_sequence)
    )
    mock_probe.return_value = WatchdogProbe(
        armed=False, detail="task 'charlie-fleet-pass' is Disabled"
    )

    fleet_dir = tmp_path / "fleet"
    with patch("charlie_work.fleet_dispatch._emit_fleet_transition") as mock_emit:
        fc = FakeClock(auto_advance=1.0)
        result = run_fleet_supervise(
            max_passes=5, clock=fc.monotonic, sleep=fc.sleep, fleet_dir_override=str(fleet_dir)
        )

    assert result.data["exit_reason"] == "head_drift"
    assert result.data["restart_requested"] is True
    mock_probe.assert_called_once()

    watchdog_calls = [
        call for call in mock_emit.call_args_list if call.args[1].adapter_kind == "fleet-watchdog"
    ]
    assert len(watchdog_calls) == 1
    entry = watchdog_calls[0].args[1]
    assert entry.health == "ERROR"
    assert watchdog_calls[0].kwargs.get("persistent") is False
    assert "disabled" in entry.last_log_line

    from charlie_work.supervisor_lifecycle import supervisor_heartbeat_path

    events = query_events(
        supervisor_heartbeat_path(str(fleet_dir)), kind="supervisor_restart_watchdog_disabled"
    )
    assert len(events) == 1
    assert events[0]["payload"]["exit_reason"] == "head_drift"


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_no_alert_when_watchdog_armed_or_unknown(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """An armed or unknown watchdog must not false-alarm on a restart exit."""
    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import WatchdogProbe

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5, full_pass_interval_seconds=1, active_cooldown_seconds=7
        ),
        notify=NotifyConfig(enabled=True, sink="file"),
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.self_deploy",
        lambda _repo_root, **_kwargs: SelfDeployResult(
            ok=True, pulled=True, changed=False, synced=False, message="already up to date"
        ),
    )

    for armed, label in ((True, "armed"), (None, "unknown")):
        sha_sequence = iter(["abc123", "def456", "def456"])
        monkeypatch.setattr(
            "charlie_work.fleet_dispatch.read_head_sha", lambda _root: next(sha_sequence)
        )
        mock_probe.return_value = WatchdogProbe(armed=armed, detail=f"task state {label}")
        with patch("charlie_work.fleet_dispatch._emit_fleet_transition") as mock_emit:
            fc = FakeClock(auto_advance=1.0)
            run_fleet_supervise(
                max_passes=5,
                clock=fc.monotonic,
                sleep=fc.sleep,
                fleet_dir_override=str(tmp_path / "fleet"),
            )
        watchdog_calls = [
            call
            for call in mock_emit.call_args_list
            if call.args[1].adapter_kind == "fleet-watchdog"
        ]
        assert watchdog_calls == [], f"unexpected watchdog alert when {label}"


@patch("charlie_work.fleet_dispatch.probe_fleet_watchdog")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_alerts_when_watchdog_disabled_on_self_deploy(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_probe: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """The self-deploy head-moved restart site also alerts when the watchdog is off."""
    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import WatchdogProbe

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5, full_pass_interval_seconds=1, active_cooldown_seconds=7
        ),
        notify=NotifyConfig(enabled=True, sink="file"),
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.self_deploy",
        lambda _repo_root, **_kwargs: SelfDeployResult(
            ok=True,
            pulled=True,
            changed=True,
            synced=False,
            head_changed=True,
            from_sha="aaa111",
            to_sha="bbb222",
            message="fast-forwarded",
        ),
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.read_head_sha", lambda _root: "bbb222")
    mock_probe.return_value = WatchdogProbe(
        armed=False, detail="task 'charlie-fleet-pass' is Disabled"
    )

    fleet_dir = tmp_path / "fleet"
    with patch("charlie_work.fleet_dispatch._emit_fleet_transition") as mock_emit:
        fc = FakeClock(auto_advance=1.0)
        result = run_fleet_supervise(
            max_passes=5, clock=fc.monotonic, sleep=fc.sleep, fleet_dir_override=str(fleet_dir)
        )

    assert result.data["exit_reason"] == "self_deploy"
    assert result.data["restart_requested"] is True
    mock_probe.assert_called_once()
    watchdog_calls = [
        call for call in mock_emit.call_args_list if call.args[1].adapter_kind == "fleet-watchdog"
    ]
    assert len(watchdog_calls) == 1
    assert watchdog_calls[0].args[1].health == "ERROR"
    assert watchdog_calls[0].kwargs.get("persistent") is False
    assert "disabled" in watchdog_calls[0].args[1].last_log_line
    from charlie_work.supervisor_lifecycle import supervisor_heartbeat_path

    sd_events = query_events(
        supervisor_heartbeat_path(str(fleet_dir)), kind="supervisor_restart_watchdog_disabled"
    )
    assert len(sd_events) == 1
    assert sd_events[0]["payload"]["exit_reason"] == "self_deploy"


@patch("charlie_work.fleet_dispatch.emit_digest")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_self_deploy_error_dedups_across_passes(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_emit_digest: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Issue #554: a persistent self-deploy ERROR emits once, not every supervisor pass."""
    from charlie_work.config import NotifyConfig

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        ),
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        ),
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    mock_lock.return_value = MagicMock()

    deploy_mock = MagicMock(
        return_value=SelfDeployResult(
            ok=False,
            pulled=False,
            changed=False,
            synced=False,
            error="venv pth repair failed: Access is denied",
        )
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(
        max_passes=2,
        clock=fc.monotonic,
        sleep=fc.sleep,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    assert mock_emit_digest.call_count == 1
    digest = mock_emit_digest.call_args[0][1]
    assert len(digest.transitions) == 1
    assert digest.transitions[0].health == "ERROR"
    assert digest.transitions[0].previous_health is None


@patch("charlie_work.fleet_dispatch.emit_digest")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_self_deploy_failure_success_failure_emits_three_transitions(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_emit_digest: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Issue #817 AC1: failure -> success -> failure must emit three digest
    entries, not one."""
    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import _fleet_health_state_path
    from charlie_work.fleet_dispatch import _load_fleet_health_state as _load_state

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        ),
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        ),
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    mock_lock.return_value = MagicMock()

    deploy_mock = MagicMock(
        side_effect=[
            SelfDeployResult(
                ok=False,
                pulled=False,
                changed=False,
                synced=False,
                error="fatal: Not possible to fast-forward, aborting.",
            ),
            SelfDeployResult(
                ok=True,
                pulled=True,
                changed=False,
                synced=False,
                from_sha="abc123",
                to_sha="abc123",
                message="already up to date",
            ),
            SelfDeployResult(
                ok=False,
                pulled=False,
                changed=False,
                synced=False,
                error="fatal: Not possible to fast-forward, aborting.",
            ),
        ]
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(
        max_passes=3,
        clock=fc.monotonic,
        sleep=fc.sleep,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    assert mock_emit_digest.call_count == 3
    healths = [call.args[1].transitions[0].health for call in mock_emit_digest.call_args_list]
    assert healths == ["ERROR", "OK", "ERROR"]
    previous = [
        call.args[1].transitions[0].previous_health for call in mock_emit_digest.call_args_list
    ]
    assert previous == [None, "ERROR", "OK"]

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    assert _load_state(state_file) == {"self-deploy:-1": "ERROR"}


@patch("charlie_work.fleet_dispatch.emit_digest")
@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_self_deploy_success_clears_error_baseline(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    mock_emit_digest: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """Issue #817 AC2: after a failure -> success sequence, the *persisted*
    baseline sidecar itself reads back the healthy value -- not just the
    digest object returned in-process for that pass -- proving state
    genuinely moved off the ERROR latch. This is the fact AC1's third
    (failure) emission depends on: if the sidecar file did not actually
    change, the in-memory digest assertion alone would not distinguish a
    real fix from one that merely happens to return the right object once.
    """
    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import _fleet_health_state_path
    from charlie_work.fleet_dispatch import _load_fleet_health_state as _load_state

    cfg = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
            active_cooldown_seconds=7,
        ),
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        ),
    )
    mock_load_config.return_value = cfg
    mock_fleet_loop.return_value = _drained_fleet_result()
    mock_lock.return_value = MagicMock()

    deploy_mock = MagicMock(
        side_effect=[
            SelfDeployResult(
                ok=False, pulled=False, changed=False, synced=False, error="pull failed"
            ),
            SelfDeployResult(
                ok=True,
                pulled=True,
                changed=False,
                synced=False,
                from_sha="abc123",
                to_sha="abc123",
                message="already up to date",
            ),
        ]
    )
    monkeypatch.setattr("charlie_work.fleet_dispatch.self_deploy", deploy_mock)

    fc = FakeClock(auto_advance=1.0)
    run_fleet_supervise(
        max_passes=2,
        clock=fc.monotonic,
        sleep=fc.sleep,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    assert _load_state(state_file) == {"self-deploy:-1": "OK"}
