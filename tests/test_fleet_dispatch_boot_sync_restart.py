from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from _fleet_dispatch_fixtures import (
    _drained_fleet_result,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from _supervise_fixtures import _make_fake_runner
from charlie_work import cli, layout
from charlie_work.command_result import CommandResult
from charlie_work.config import OrchestratorConfig, SupervisorConfig
from charlie_work.fleet_dispatch import (
    RESTART_EXIT_REASONS,
    WatchdogProbe,
    run_fleet_supervise,
)
from charlie_work.host.fakes import FakeClock
from charlie_work.instrumentation import query_events
from charlie_work.pending_sync import (
    BOOT_SYNC_EXIT_REASON,
    BootSyncRepair,
    heal_pending_sync_at_boot,
)
from charlie_work.subprocess_runner import RunResult
from charlie_work.supervisor_lifecycle import supervisor_heartbeat_path

_WATCHDOG_KIND = "supervisor_restart_watchdog_disabled"
_WATCHDOG_UNKNOWN = WatchdogProbe(armed=None, detail="not probed (mocked)")
_WATCHDOG_DISARMED = WatchdogProbe(armed=False, detail="task 'charlie-fleet-pass' is Disabled")

_PROBE_DRIFT = RunResult(1, "", "")
_PROBE_CLEAN = RunResult(0, "", "")
_PROBE_UV_ERROR = RunResult(2, "", "error: Failed to parse `uv.lock`", error="command exited 2")
_PROBE_TIMED_OUT = RunResult(None, "", "", timed_out=True, error="command timed out after 30s")
_SYNC_OK = RunResult(0, "", "")
_SYNC_FAILED = RunResult(1, "", "error: failed to build a wheel")

_CHECK_ARGV = ["uv", "sync", "--locked", "--check", "--inexact"]
_SYNC_ARGV = ["uv", "sync", "--locked", "--inexact"]


class _Run:
    def __init__(self, fleet_dir: Path, watchdog: WatchdogProbe) -> None:
        self.fleet_dir = fleet_dir
        self.lock = MagicMock(name="supervisor_lock")
        self.load_config = MagicMock(
            name="load_layered_config",
            return_value=OrchestratorConfig(
                supervisor=SupervisorConfig(
                    poll_interval_seconds=5,
                    full_pass_interval_seconds=1,
                    active_cooldown_seconds=7,
                )
            ),
        )
        self.fleet_loop = MagicMock(name="fleet_loop", return_value=_drained_fleet_result())
        self.probe = MagicMock(name="probe_fleet_watchdog", return_value=watchdog)
        self.emit = MagicMock(name="_emit_fleet_transition")

    def watchdog_events(self) -> list[dict]:
        return query_events(supervisor_heartbeat_path(str(self.fleet_dir)), kind=_WATCHDOG_KIND)


def _supervise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heal: Callable[..., BootSyncRepair],
    *,
    watchdog: WatchdogProbe = _WATCHDOG_UNKNOWN,
    run: _Run | None = None,
) -> tuple[CommandResult, _Run]:
    run = run or _Run(tmp_path / "fleet", watchdog)
    for name, replacement in (
        ("try_acquire_supervisor_lock", lambda *_a, **_k: run.lock),
        ("load_layered_config", run.load_config),
        ("fleet_loop", run.fleet_loop),
        ("probe_fleet_watchdog", run.probe),
        ("_emit_fleet_transition", run.emit),
        ("heal_pending_sync_at_boot", heal),
    ):
        monkeypatch.setattr(f"charlie_work.fleet_dispatch.{name}", replacement)
    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(
        max_passes=1, clock=fc.monotonic, sleep=fc.sleep, fleet_dir_override=str(run.fleet_dir)
    )
    return result, run


def _stub_repair(outcome: BootSyncRepair) -> Callable[..., BootSyncRepair]:
    return lambda *_a, **_k: outcome


def _real_repair(
    tmp_path: Path, responses: list[RunResult]
) -> tuple[Callable[..., BootSyncRepair], list[tuple[list[str], Path, int]]]:
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    runner, calls = _make_fake_runner(list(responses))

    def heal(
        _repo_root: Path, *, state_root: Path, live_count: Callable[[], int]
    ) -> BootSyncRepair:
        return heal_pending_sync_at_boot(
            tmp_path,
            state_root=layout.default_state_root(tmp_path),
            live_count=live_count,
            run_command=runner,
        )

    return heal, calls


def _boot_sync_events(tmp_path: Path) -> list[dict]:
    state_path = layout.state_file_path(layout.default_state_root(tmp_path))
    return query_events(state_path, kind="self_deploy_boot_sync")


def _exit_code(result: CommandResult, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(cli, "run_fleet_supervise", lambda **_kwargs: result)
    monkeypatch.setattr(cli, "raise_supervisor_to_normal", lambda *_a, **_k: None, raising=False)
    return cli.main(["fleet", "supervise"])


def test_boot_sync_is_a_member_of_the_restart_vocabulary() -> None:
    assert BOOT_SYNC_EXIT_REASON in RESTART_EXIT_REASONS


def test_synced_repair_requests_restart_before_config_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heal, calls = _real_repair(tmp_path, [_PROBE_DRIFT, _SYNC_OK, _PROBE_CLEAN])

    result, run = _supervise(tmp_path, monkeypatch, heal)

    assert [c[0] for c in calls] == [_CHECK_ARGV, _SYNC_ARGV, _CHECK_ARGV]
    assert result.ok is True
    assert result.data["exit_reason"] == BOOT_SYNC_EXIT_REASON
    assert result.data["restart_requested"] is True
    run.load_config.assert_not_called()
    run.fleet_loop.assert_not_called()
    run.lock.release.assert_called_once_with()
    assert _exit_code(result, monkeypatch) == cli.EXIT_RESTART_REQUESTED


def test_sync_that_leaves_drift_does_not_request_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heal, calls = _real_repair(tmp_path, [_PROBE_DRIFT, _SYNC_OK, _PROBE_DRIFT])

    result, run = _supervise(tmp_path, monkeypatch, heal)

    assert result.data["restart_requested"] is False
    assert result.data["exit_reason"] == "max_passes"
    run.load_config.assert_called_once()
    run.fleet_loop.assert_called_once()
    assert _exit_code(result, monkeypatch) == 0

    assert [c[0] for c in calls] == [_CHECK_ARGV, _SYNC_ARGV, _CHECK_ARGV]
    (event,) = _boot_sync_events(tmp_path)
    assert event["payload"]["synced"] is False
    assert event["payload"]["post_sync_check"] == "drift"
    assert "did not converge" in event["payload"]["error"]


@pytest.mark.parametrize(
    "post_probe",
    [
        pytest.param(_PROBE_UV_ERROR, id="uv-error"),
        pytest.param(_PROBE_TIMED_OUT, id="timeout"),
    ],
)
def test_inconclusive_post_sync_probe_still_requests_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, post_probe: RunResult
) -> None:
    heal, calls = _real_repair(tmp_path, [_PROBE_DRIFT, _SYNC_OK, post_probe])

    result, run = _supervise(tmp_path, monkeypatch, heal)

    assert [c[0] for c in calls] == [_CHECK_ARGV, _SYNC_ARGV, _CHECK_ARGV]
    assert result.data["restart_requested"] is True
    assert result.data["exit_reason"] == BOOT_SYNC_EXIT_REASON
    run.load_config.assert_not_called()

    (event,) = _boot_sync_events(tmp_path)
    assert event["payload"]["synced"] is True
    assert event["payload"]["post_sync_check"] == "inconclusive"


@pytest.mark.parametrize(
    "responses",
    [
        pytest.param([_PROBE_CLEAN], id="nothing-to-repair"),
        pytest.param([_PROBE_DRIFT, _SYNC_FAILED], id="sync-failed"),
    ],
)
def test_unsynced_real_repair_does_not_request_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, responses: list[RunResult]
) -> None:
    heal, _argv = _real_repair(tmp_path, responses)

    result, run = _supervise(tmp_path, monkeypatch, heal)

    assert result.data["restart_requested"] is False
    assert result.data["exit_reason"] == "max_passes"
    run.load_config.assert_called_once()
    run.fleet_loop.assert_called_once()
    assert _exit_code(result, monkeypatch) == 0


def test_deferred_repair_does_not_request_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deferred = BootSyncRepair(
        detected_via="marker", deferred=True, detail="2 live fleet runner(s) still active"
    )

    result, run = _supervise(tmp_path, monkeypatch, _stub_repair(deferred))

    assert result.data["restart_requested"] is False
    assert result.data["exit_reason"] == "max_passes"
    run.load_config.assert_called_once()


def test_restart_follows_synced_even_when_detail_is_also_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = BootSyncRepair(detected_via="probe", synced=True, detail="advisory note")

    result, run = _supervise(tmp_path, monkeypatch, _stub_repair(outcome))

    assert result.data["restart_requested"] is True
    run.load_config.assert_not_called()


def test_disarmed_watchdog_is_alerted_on_a_boot_sync_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = BootSyncRepair(detected_via="probe", synced=True)

    result, run = _supervise(
        tmp_path, monkeypatch, _stub_repair(outcome), watchdog=_WATCHDOG_DISARMED
    )

    assert result.data["restart_requested"] is True
    run.probe.assert_called_once_with()
    events = run.watchdog_events()
    assert len(events) == 1
    assert events[0]["payload"]["exit_reason"] == BOOT_SYNC_EXIT_REASON
    run.emit.assert_not_called()


def test_watchdog_probe_failure_still_releases_the_supervisor_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _Run(tmp_path / "fleet", _WATCHDOG_UNKNOWN)
    run.probe.side_effect = RuntimeError("schtasks exploded")
    outcome = BootSyncRepair(detected_via="probe", synced=True)

    with pytest.raises(RuntimeError, match="schtasks exploded"):
        _supervise(tmp_path, monkeypatch, _stub_repair(outcome), run=run)

    run.lock.release.assert_called_once_with()
    run.load_config.assert_not_called()


def test_unknown_watchdog_raises_no_alert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = BootSyncRepair(detected_via="probe", synced=True)

    result, run = _supervise(tmp_path, monkeypatch, _stub_repair(outcome))

    assert result.data["restart_requested"] is True
    run.probe.assert_called_once_with()
    assert run.watchdog_events() == []
