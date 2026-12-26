from __future__ import annotations

import argparse
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from charlie_work import cli, runners_provision_allocate_command
from charlie_work.config import (
    OrchestratorConfig,
    RunnerAllocationConfig,
    RunnerScalingConfig,
)
from charlie_work.command_result import CommandResult
from ci_fleet.charlie_work_adapter import ScaleAction
from ci_fleet.runners import ScaleDecision


def _provision_config(
    *,
    scaling_enabled: bool = True,
    managed_root: str = "",
    max_runners: int = 10,
) -> OrchestratorConfig:
    return OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(
            enabled=scaling_enabled,
            managed_root=managed_root,
            max_runners=max_runners,
        ),
        runner_allocation=RunnerAllocationConfig(),
    )


def _provision_args(*, dry_run: bool = False, fleet_wide: bool = False) -> argparse.Namespace:
    cli_args = ["runners", "provision"]
    if dry_run:
        cli_args.append("--dry-run")
    if fleet_wide:
        cli_args.append("--fleet-wide")
    return cli.build_parser().parse_args(cli_args)


def test_run_runners_provision_refuses_when_scaling_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli, "load_layered_config", lambda *a, **k: _provision_config(scaling_enabled=False)
    )

    result = cli.run_runners_provision(_provision_args())

    assert result.ok is False
    assert "not enabled" in result.message


def test_run_runners_provision_inert_when_demand_within_capacity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli, "load_layered_config", lambda *a, **k: _provision_config(managed_root=str(tmp_path))
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "observe_runner_pool", lambda *a, **k: MagicMock()
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "is_in_cooldown", lambda *a, **k: False
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(action=ScaleAction.NONE, count=0, reason="Pool is balanced"),
    )

    provision_mock = MagicMock()
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.provision_runner", provision_mock)

    result = cli.run_runners_provision(_provision_args())

    assert result.ok is True
    assert "no action" in result.message
    provision_mock.assert_not_called()


def test_run_runners_provision_inert_at_max_runners(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli,
        "load_layered_config",
        lambda *a, **k: _provision_config(managed_root=str(tmp_path), max_runners=2),
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "observe_runner_pool", lambda *a, **k: MagicMock()
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "is_in_cooldown", lambda *a, **k: False
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(
            action=ScaleAction.NONE, count=0, reason="At max_runners limit (2)"
        ),
    )

    provision_mock = MagicMock()
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.provision_runner", provision_mock)

    result = cli.run_runners_provision(_provision_args())

    assert result.ok is True
    assert "no action" in result.message
    assert "max_runners" in result.data["decision"]["reason"]
    provision_mock.assert_not_called()


def test_run_runners_provision_invokes_provision_runner_on_scale_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli, "load_layered_config", lambda *a, **k: _provision_config(managed_root=str(tmp_path))
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "observe_runner_pool",
        lambda *a, **k: MagicMock(busy_runners=2),
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "is_in_cooldown", lambda *a, **k: False
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(
            action=ScaleAction.UP, count=1, reason="Queue has 5 waiting job(s)"
        ),
    )

    provision_mock = MagicMock(
        return_value=MagicMock(ok=True, runner_name="cw-selfhost-5", runner_dir=tmp_path / "cw-5")
    )
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.provision_runner", provision_mock)
    record_mock = MagicMock()
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.record_scale_event", record_mock)

    result = cli.run_runners_provision(_provision_args())

    assert result.ok is True
    assert "scaled up" in result.message
    provision_mock.assert_called_once()
    pos_args, _ = provision_mock.call_args
    assert pos_args[2] == 2
    record_mock.assert_called_once()
    assert record_mock.call_args[0][1] == "up"


def test_run_runners_provision_forwards_affinity_knobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)

    config = OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(enabled=True, managed_root=str(tmp_path)),
        runner_allocation=RunnerAllocationConfig(reserved_threads=4, threads_per_slot=6),
    )
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "observe_runner_pool",
        lambda *a, **k: MagicMock(busy_runners=0),
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "is_in_cooldown", lambda *a, **k: False
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(action=ScaleAction.UP, count=1, reason="test"),
    )

    provision_mock = MagicMock(return_value=MagicMock(ok=True, runner_name="jc-1"))
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.provision_runner", provision_mock)
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.record_scale_event", MagicMock())

    result = cli.run_runners_provision(_provision_args())

    assert result.ok is True
    provision_mock.assert_called_once()
    _, kwargs = provision_mock.call_args
    assert kwargs["reserved_threads"] == 4
    assert kwargs["threads_per_slot"] == 6


def test_run_runners_provision_refuses_scale_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli, "load_layered_config", lambda *a, **k: _provision_config(managed_root=str(tmp_path))
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "observe_runner_pool", lambda *a, **k: MagicMock()
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "is_in_cooldown", lambda *a, **k: False
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(
            action=ScaleAction.DOWN, count=1, reason="Pool has been idle for 15 minutes"
        ),
    )

    provision_mock = MagicMock()
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.provision_runner", provision_mock)
    scale_down_mock = MagicMock()
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.scale_down_idle_runners", scale_down_mock)

    result = cli.run_runners_provision(_provision_args())

    assert result.ok is True
    assert "declined" in result.message.lower()
    assert result.data["declined"] is True
    provision_mock.assert_not_called()
    scale_down_mock.assert_not_called()


def test_run_runners_provision_dry_run_does_not_execute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli, "load_layered_config", lambda *a, **k: _provision_config(managed_root=str(tmp_path))
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "observe_runner_pool",
        lambda *a, **k: MagicMock(busy_runners=2),
    )
    monkeypatch.setattr(
        runners_provision_allocate_command, "is_in_cooldown", lambda *a, **k: False
    )
    monkeypatch.setattr(
        runners_provision_allocate_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(
            action=ScaleAction.UP, count=1, reason="Queue has 5 waiting job(s)"
        ),
    )

    provision_mock = MagicMock()
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.provision_runner", provision_mock)

    result = cli.run_runners_provision(_provision_args(dry_run=True))

    assert result.ok is True
    assert "no action" in result.message
    provision_mock.assert_not_called()


def test_main_dispatches_runners_provision(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = MagicMock(return_value=CommandResult(True, "provision ok", {}))
    monkeypatch.setattr(cli, "run_runners_provision", mock)

    exit_code = cli.main(["runners", "provision"])

    mock.assert_called_once()
    assert exit_code == 0
