from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from _fleet_dispatch_fixtures import (
    _drained_fleet_result,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from charlie_work.config import OrchestratorConfig, SupervisorConfig
from charlie_work.fleet_dispatch import FleetLocalSnapshot, run_fleet_supervise
from charlie_work.fleet_stop import read_fleet_stop_request, write_fleet_stop_request
from charlie_work.host.fakes import FakeClock
from charlie_work.supervise import LocalSnapshot


def _fleet_snap(live_count: int) -> FleetLocalSnapshot:
    return FleetLocalSnapshot(
        frozenset(
            {
                (
                    "owner/repo",
                    LocalSnapshot(
                        live_count=live_count,
                        sidecar_mtimes=frozenset(),
                        verdict_mtimes=frozenset(),
                    ),
                )
            }
        )
    )


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_drain_exits_pre_pass_when_already_at_zero(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """Round-4 review, required change 1: ``FleetStopState.drain_tick``'s
    pre-pass ``return True`` branch, reached when a drain is already latched
    and the live-worker count is already 0 with no pass due -- as opposed to
    the post-pass ``drain_complete_if_empty`` variant the existing
    ``..._exits_at_zero`` test above exercises."""
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=100,
        )
    )

    call_count = {"n": 0}

    def _first_pass_requests_drain(**_kwargs: Any) -> Any:
        call_count["n"] += 1
        if call_count["n"] == 1:
            write_fleet_stop_request(str(tmp_path), drain=True)
        return _drained_fleet_result()

    mock_fleet_loop.side_effect = _first_pass_requests_drain

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._take_fleet_snapshot",
        MagicMock(
            side_effect=[
                _fleet_snap(1),
                _fleet_snap(1),
                _fleet_snap(0),
                _fleet_snap(0),
            ]
        ),
    )

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(
        fleet_dir_override=str(tmp_path), clock=fc.monotonic, sleep=fc.sleep, max_passes=3
    )

    assert result.ok is True
    assert result.data["exit_reason"] == "operator_stop_drained"
    assert result.data["restart_requested"] is False
    assert mock_fleet_loop.call_count == 1
    assert mock_fleet_loop.call_args.kwargs["drain"] is False
    assert read_fleet_stop_request(str(tmp_path)) is None
    mocks = _patch_self_deploy_for_fleet_tests
    assert mocks["record_supervisor_exit"].call_args.kwargs["reason"] == "operator_stop_drained"


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_suppresses_head_drift_while_draining(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """Round-4 review, required change 2: ``current_head = startup_head if
    drain_state.draining else read_head_sha(...)`` must not let an external
    HEAD move exit the supervisor with ``head_drift`` while a drain is
    latched."""
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
        )
    )

    call_count = {"n": 0}

    def _first_pass_requests_drain(**_kwargs: Any) -> Any:
        call_count["n"] += 1
        if call_count["n"] == 1:
            write_fleet_stop_request(str(tmp_path), drain=True)
        return _drained_fleet_result()

    mock_fleet_loop.side_effect = _first_pass_requests_drain

    read_head_mock = MagicMock(side_effect=["same-sha", "same-sha", "drifted-sha", "drifted-sha"])
    monkeypatch.setattr("charlie_work.fleet_dispatch.read_head_sha", read_head_mock)

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._take_fleet_snapshot",
        MagicMock(
            side_effect=[
                _fleet_snap(1),
                _fleet_snap(1),
                _fleet_snap(1),
                _fleet_snap(1),
                _fleet_snap(0),
            ]
        ),
    )

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(
        fleet_dir_override=str(tmp_path), clock=fc.monotonic, sleep=fc.sleep, max_passes=3
    )

    assert result.ok is True
    assert result.data["exit_reason"] == "operator_stop_drained"
    assert result.data["restart_requested"] is False
    assert read_head_mock.call_count == 2
    assert mock_fleet_loop.call_count == 2
    assert mock_fleet_loop.call_args_list[0].kwargs["drain"] is False
    assert mock_fleet_loop.call_args_list[1].kwargs["drain"] is True
    assert read_fleet_stop_request(str(tmp_path)) is None
    mocks = _patch_self_deploy_for_fleet_tests
    assert mocks["record_supervisor_exit"].call_args.kwargs["reason"] == "operator_stop_drained"


@patch("charlie_work.fleet_dispatch.fleet_loop")
@patch("charlie_work.fleet_dispatch.load_layered_config")
@patch("charlie_work.fleet_dispatch.try_acquire_supervisor_lock")
def test_run_fleet_supervise_plain_stop_overrides_a_latched_drain(
    mock_lock: MagicMock,
    mock_load_config: MagicMock,
    mock_fleet_loop: MagicMock,
    monkeypatch: Any,
    tmp_path: Path,
    _patch_self_deploy_for_fleet_tests: dict[str, MagicMock],
) -> None:
    """Round-4 review, required change 3: a plain ``fleet stop`` marker
    landing while a drain is already latched must win at the
    ``run_fleet_supervise`` level -- exit with ``operator_stop`` (not
    ``operator_stop_drained``) and consume the marker -- the same "last
    write wins" semantics ``test_last_write_wins_on_repeat_requests`` proves
    at the marker-file primitive level, but never yet driven through the
    actual supervisor loop with a drain already ``latched`` (``FleetStopState
    .poll_stop_marker``'s ``request.get("drain")`` check ignores
    ``self._draining`` entirely, by design -- this is what proves it).
    """
    mock_load_config.return_value = OrchestratorConfig(
        supervisor=SupervisorConfig(
            poll_interval_seconds=5,
            full_pass_interval_seconds=1,
        )
    )
    write_fleet_stop_request(str(tmp_path), drain=True)

    def _pass_overrides_with_plain_stop(**_kwargs: Any) -> Any:
        write_fleet_stop_request(str(tmp_path), drain=False)
        return _drained_fleet_result()

    mock_fleet_loop.side_effect = _pass_overrides_with_plain_stop

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._take_fleet_snapshot",
        MagicMock(
            side_effect=[
                _fleet_snap(2),
                _fleet_snap(2),
                _fleet_snap(1),
            ]
        ),
    )

    fc = FakeClock(auto_advance=1.0)
    result = run_fleet_supervise(
        fleet_dir_override=str(tmp_path), clock=fc.monotonic, sleep=fc.sleep, max_passes=3
    )

    assert result.ok is True
    assert result.data["exit_reason"] == "operator_stop"
    assert result.data["restart_requested"] is False
    assert mock_fleet_loop.call_count == 1
    assert mock_fleet_loop.call_args.kwargs["drain"] is True
    assert read_fleet_stop_request(str(tmp_path)) is None
    mocks = _patch_self_deploy_for_fleet_tests
    assert mocks["record_supervisor_exit"].call_args.kwargs["reason"] == "operator_stop"
