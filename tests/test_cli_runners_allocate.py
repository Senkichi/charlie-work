from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from _fake_transport import make_github
from charlie_work import (
    cli,
    fleet_dispatch,
    runners_pool_command,
)
from charlie_work.config import (
    OrchestratorConfig,
    RunnerAllocationConfig,
    RunnerScalingConfig,
)
from charlie_work.ci_fleet_client import CiFleetClient
from charlie_work.fleet_dispatch import _CiFleetDirtyCheck
from ci_fleet.charlie_work_adapter import ScaleAction
from ci_fleet.runner_allocation import AllocationPlan
from ci_fleet.runner_allocation_pass import AllocationPassResult
from ci_fleet.runners import ScaleDecision


def test_run_runners_allocate_loud_on_absent_global_layer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)

    args = cli.build_parser().parse_args(["--fleet-dir", str(tmp_path), "runners", "allocate"])
    result = cli.run_runners_allocate(args)

    assert result.ok is False, (
        "an absent required global layer must fail the command, not silently "
        "default runner_allocation to disabled"
    )
    assert "config load failed" in result.message, (
        f"the failure must name the config load, not 'not enabled': {result.message!r}"
    )
    assert "cannot decide runner_allocation" in result.message, (
        f"the failure must name runner_allocation: {result.message!r}"
    )
    assert str(tmp_path / "config.yaml") in result.message, (
        "the expected global config path must appear in the failure message"
    )
    assert "absent" in result.message, "an absent layer must read as absent in the failure message"
    assert "not enabled" not in result.message, (
        "the silent-disable 'not enabled' message must NOT appear when the real "
        "cause is an unreachable global layer"
    )


def test_run_runners_allocate_forces_dry_run_when_ci_fleet_is_dirty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    config = OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(managed_root=str(tmp_path)),
        runner_allocation=RunnerAllocationConfig(enabled=True),
    )
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    gh, _, _ = make_github(tmp_path)
    monkeypatch.setattr(cli, "GitHub", lambda *a, **k: gh)

    dirty_check = _CiFleetDirtyCheck(
        is_dirty=True,
        repo_root=tmp_path / "ci_fleet",
        dirty_paths=(" M src/runner_allocation.py",),
    )
    monkeypatch.setattr(
        fleet_dispatch,
        "_ci_fleet_worktree_dirty",
        lambda _module_file=None: dirty_check,
    )
    plan = AllocationPlan(budget=4, budget_reason="configured", targets=(), changes=())
    pass_result = AllocationPassResult(ok=True, plan=plan, notes=())
    pass_mock = MagicMock(return_value=pass_result)
    monkeypatch.setattr(fleet_dispatch, "run_allocation_pass", pass_mock)

    args = cli.build_parser().parse_args(["runners", "allocate"])
    outcome = cli.run_runners_allocate(args)

    assert pass_mock.call_args.kwargs["dry_run"] is True, (
        "a dirty ci_fleet worktree must force dry_run on the CLI allocate path, "
        "not only the unattended supervisor prologue"
    )
    assert outcome.data["dry_run"] is True
    assert outcome.data["ci_fleet_worktree_dirty"]["dirty_paths"] == [
        " M src/runner_allocation.py"
    ], "the forced-dry-run reason must surface in the CommandResult data"
    assert "forced dry-run" in outcome.message, (
        f"the CLI message must say why it refused to actuate: {outcome.message!r}"
    )


def test_run_runners_autoscale_up_forwards_affinity_knobs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gh, _, _ = make_github(tmp_path)
    monkeypatch.setattr(cli, "GitHub", lambda *a, **k: gh)
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)

    config = OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(enabled=True, managed_root=str(tmp_path)),
        runner_allocation=RunnerAllocationConfig(reserved_threads=4, threads_per_slot=6),
    )
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: config)
    monkeypatch.setattr(runners_pool_command, "observe_runner_pool", lambda *a, **k: MagicMock())
    monkeypatch.setattr(runners_pool_command, "is_in_cooldown", lambda *a, **k: False)
    monkeypatch.setattr(runners_pool_command, "is_pool_idle_for_minutes", lambda *a, **k: False)
    monkeypatch.setattr(
        runners_pool_command,
        "decide_autoscale",
        lambda *a, **k: ScaleDecision(action=ScaleAction.UP, count=1, reason="test"),
    )

    provision_mock = MagicMock(return_value=MagicMock(ok=True, runner_name="jc-1"))
    monkeypatch.setattr(
        "ci_fleet.charlie_work_adapter.provision_runner",
        provision_mock,
    )

    args = cli.build_parser().parse_args(["runners", "autoscale"])
    result = runners_pool_command.run_runners_autoscale(args)

    assert result.ok is True
    provision_mock.assert_called_once()
    _, kwargs = provision_mock.call_args
    assert kwargs["reserved_threads"] == 4
    assert kwargs["threads_per_slot"] == 6


def _ensure_started_config(
    *,
    scaling_enabled: bool = True,
    allocation_enabled: bool = False,
    managed_root: str = "",
) -> OrchestratorConfig:
    return OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(
            enabled=scaling_enabled,
            managed_root=managed_root,
        ),
        runner_allocation=RunnerAllocationConfig(enabled=allocation_enabled),
    )


def test_run_runners_ensure_started_refuses_when_allocation_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli,
        "load_layered_config",
        lambda *a, **k: _ensure_started_config(allocation_enabled=True),
    )
    ensure_mock = MagicMock(return_value=(0, []))
    monkeypatch.setattr(runners_pool_command, "ensure_runners_started", ensure_mock)

    args = cli.build_parser().parse_args(["runners", "ensure-started"])
    result = runners_pool_command.run_runners_ensure_started(args)

    assert result.ok is False, (
        "ensure-started must refuse when runner_allocation is enabled, not "
        "silently relaunch parked slots"
    )
    assert "runner_allocation is enabled" in result.message, (
        f"refusal must name runner_allocation: {result.message!r}"
    )
    assert "runners allocate" in result.message, (
        f"refusal must point at the single controller: {result.message!r}"
    )
    assert "--force" in result.message, (
        f"refusal must mention the --force escape hatch: {result.message!r}"
    )
    (
        ensure_mock.assert_not_called(),
        (
            "ensure_runners_started must NOT be called when the guard refuses -- "
            "calling it would relaunch parked slots, which is the exact bug"
        ),
    )


def test_run_runners_ensure_started_force_bypasses_allocation_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    managed_root = tmp_path / "runners"
    managed_root.mkdir()
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli,
        "load_layered_config",
        lambda *a, **k: _ensure_started_config(
            allocation_enabled=True,
            managed_root=str(managed_root),
        ),
    )
    ensure_mock = MagicMock(return_value=(2, ["jc-1: launched", "jc-2: launched"]))
    monkeypatch.setattr(runners_pool_command, "ensure_runners_started", ensure_mock)

    args = cli.build_parser().parse_args(["runners", "ensure-started", "--force"])
    result = runners_pool_command.run_runners_ensure_started(args)

    assert result.ok is True, f"--force must bypass the guard and proceed: {result.message!r}"
    (
        ensure_mock.assert_called_once(),
        ("ensure_runners_started must be called when --force is passed"),
    )


def test_run_runners_ensure_started_proceeds_when_allocation_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    managed_root = tmp_path / "runners"
    managed_root.mkdir()
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli,
        "load_layered_config",
        lambda *a, **k: _ensure_started_config(
            allocation_enabled=False,
            managed_root=str(managed_root),
        ),
    )
    ensure_mock = MagicMock(return_value=(1, ["jc-1: launched"]))
    monkeypatch.setattr(runners_pool_command, "ensure_runners_started", ensure_mock)

    args = cli.build_parser().parse_args(["runners", "ensure-started"])
    result = runners_pool_command.run_runners_ensure_started(args)

    assert result.ok is True, (
        "ensure-started must proceed when runner_allocation is disabled -- "
        "the guard is not a blanket refusal"
    )
    (
        ensure_mock.assert_called_once(),
        ("ensure_runners_started must be called when allocation is disabled"),
    )


def test_run_runners_ensure_started_passes_github_client_to_launch_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    managed_root = tmp_path / "runners"
    managed_root.mkdir()
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: tmp_path)
    monkeypatch.setattr(
        cli,
        "load_layered_config",
        lambda *a, **k: _ensure_started_config(
            allocation_enabled=False,
            managed_root=str(managed_root),
        ),
    )
    ensure_mock = MagicMock(return_value=(0, []))
    monkeypatch.setattr(runners_pool_command, "ensure_runners_started", ensure_mock)

    args = cli.build_parser().parse_args(["runners", "ensure-started"])
    runners_pool_command.run_runners_ensure_started(args)

    ensure_mock.assert_called_once()
    passed = ensure_mock.call_args.kwargs.get("gh")
    assert isinstance(passed, CiFleetClient), (
        f"ensure_runners_started must get the command's Edge client, got {passed!r}"
    )


def test_ci_fleet_ensure_runners_started_accepts_github_client() -> None:
    parameters = inspect.signature(runners_pool_command.ensure_runners_started).parameters
    assert "gh" in parameters, (
        f"installed ci_fleet's ensure_runners_started has no gh parameter: {sorted(parameters)}"
    )
