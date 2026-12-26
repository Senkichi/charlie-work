from __future__ import annotations

import dataclasses
import functools
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _allocation_config,
    _make_fleet_json,
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
    _per_repo_runtime_paths,
)
from _fleet_registry_fixtures import _run
from _heartbeat_check_fixtures import _load_heartbeat_check
from charlie_work.config import (
    OrchestratorConfig,
    RunnersConfig,
    RunnerScalingConfig,
    RuntimeConfig,
)
from charlie_work.fleet_dispatch import (
    _run_fleet_allocation_prologue,
    _run_fleet_autoscale_prologue,
    _run_fleet_reap_sweep,
    fleet_loop,
)
from charlie_work.fleet_lanes import REAL_LANE_PORTS, LaneOpener, open_lane
from charlie_work.fleet_registry import _load_registry
from charlie_work.instrumentation import query_events
from ci_fleet.charlie_work_adapter import ScaleAction
from ci_fleet.runners import ScaleDecision

_ROOTLESS_VALUES = [None, "", "__absent__"]


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


def _rootless_entry(root_value: object) -> dict[str, object]:
    entry: dict[str, object] = {"name_with_owner": "owner/rootless"}
    if root_value != "__absent__":
        entry["repo_root"] = root_value
    return entry


def _supervisor_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cwd_repo = tmp_path / "supervisor-cwd"
    (cwd_repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(cwd_repo)
    return cwd_repo


@contextmanager
def _lane_stack(fleet_dir: Path) -> Iterator[tuple[LaneOpener, MagicMock]]:
    app_class = MagicMock()
    ports = dataclasses.replace(
        REAL_LANE_PORTS,
        load_layered_config=lambda *_args, **_kwargs: OrchestratorConfig(),
        GitHub=MagicMock(),
        OrchestratorApp=app_class,
    )
    opener = functools.partial(
        open_lane,
        fleet_state_path=fleet_dir / "state.json",
        ports=ports,
    )
    with (
        patch("charlie_work.fleet_dispatch._run_fleet_allocation_prologue", return_value=[]),
        patch("charlie_work.fleet_dispatch._run_fleet_autoscale_prologue", return_value=[]),
        patch("charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep", return_value=[]),
    ):
        yield opener, app_class


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_fleet_loop_treats_rootless_entry_as_stale_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    _supervisor_cwd(tmp_path, monkeypatch)
    _make_fleet_json(tmp_path, fleet_dir, {"owner/rootless": _rootless_entry(root_value)})

    with _lane_stack(fleet_dir) as (opener, app_class):
        result = fleet_loop(
            fleet_dir_override=str(fleet_dir),
            global_config=None,
            work_only=False,
            lane_opener=opener,
        )

    assert app_class.call_count == 0
    assert result.ok is True
    assert result.data["repos"]["owner/rootless"].get("stale") is True
    assert "owner/rootless" in result.data.get("stale", [])
    stale_events = [
        e
        for e in query_events(fleet_dir / "state.json", kind="fleet_registry_stale_entry")
        if e["payload"]["repo_key"] == "owner/rootless"
    ]
    assert [e["payload"]["reason"] for e in stale_events] == ["repo_root_unrecorded"]
    assert [e["payload"]["repo_root"] for e in stale_events] == [""]


def test_fleet_loop_prunes_dated_rootless_entry_after_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    _supervisor_cwd(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    dated = _rootless_entry(None)
    dated["last_seen"] = _iso(now - timedelta(days=10))
    undated = {"name_with_owner": "owner/undated", "repo_root": ""}
    _make_fleet_json(tmp_path, fleet_dir, {"owner/rootless": dated, "owner/undated": undated})
    global_config = OrchestratorConfig(runtime=RuntimeConfig(fleet_registry_stale_grace_days=7))

    with _lane_stack(fleet_dir) as (opener, app_class):
        result = fleet_loop(
            fleet_dir_override=str(fleet_dir),
            global_config=global_config,
            work_only=False,
            now=now,
            lane_opener=opener,
        )

    assert app_class.call_count == 0
    assert result.data.get("pruned", []) == ["owner/rootless"]
    remaining = _load_registry(fleet_dir / "fleet.json")["repos"]
    assert list(remaining) == ["owner/undated"]


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_fleet_status_reports_rootless_entry_as_stale_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    entry = _rootless_entry(root_value)
    entry["last_seen"] = _iso(datetime.now(UTC))
    _write_fleet(fleet_dir, {"owner/rootless": entry})

    result = _run("status", str(fleet_dir))

    assert "owner/rootless" not in result.data["repos"]
    assert result.data["stale"] == [{"repo_key": "owner/rootless", "repo_root": ""}]


@pytest.mark.parametrize("root_value", [None, ""])
def test_heartbeat_load_repos_skips_rootless_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    hb = _load_heartbeat_check()
    fleet_dir = tmp_path / "fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    live_root = tmp_path / "live"
    live_root.mkdir()
    entries = {
        "owner/rootless": {"repo_root": root_value, "state_dir": str(tmp_path / "s1")},
        "owner/live": {"repo_root": str(live_root), "state_dir": str(tmp_path / "s2")},
    }
    _write_fleet(fleet_dir, entries)
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    repos, error = hb.load_repos()

    assert error is None
    assert [r.slug for r in repos] == ["owner/live"]


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_fleet_status_reports_stored_retired_rootless_entry_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    entry = _rootless_entry(root_value)
    entry["retired"] = True
    _write_fleet(fleet_dir, {"owner/rootless": entry})

    result = _run("status", str(fleet_dir))

    assert "owner/rootless" not in result.data["repos"]
    assert result.data["retired"] == []
    assert result.data["stale"] == [{"repo_key": "owner/rootless", "repo_root": ""}]


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_allocation_prologue_rootless_registry_never_anchors_on_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    _write_fleet(fleet_dir, {"owner/rootless": _rootless_entry(root_value)})

    with (
        patch("charlie_work.fleet_dispatch.GitHub") as mock_gh,
        patch("charlie_work.fleet_dispatch.run_allocation_pass") as mock_pass,
    ):
        events = _run_fleet_allocation_prologue(
            str(fleet_dir),
            _allocation_config(enabled=True, managed_root="C:/actions-runners"),
            dry_run=True,
        )

    assert events == [
        {
            "repo_key": "fleet",
            "type": "runner_allocation_skipped",
            "reason": "no usable repo root in the fleet registry",
        }
    ]
    mock_gh.assert_not_called()
    mock_pass.assert_not_called()


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_autoscale_prologue_rootless_registry_finds_no_representative(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    root_value: object,
) -> None:
    fleet_dir = tmp_path / "fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    _write_fleet(fleet_dir, {"owner/rootless": _rootless_entry(root_value)})

    global_config = OrchestratorConfig(
        runners=RunnersConfig(fleet_autoscale_prologue=True),
        runner_scaling=RunnerScalingConfig(enabled=True, managed_root=str(tmp_path)),
    )
    repo_config = OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(enabled=True, managed_root=str(tmp_path)),
    )

    with (
        patch(
            "charlie_work.registered_repos.load_layered_config", return_value=repo_config
        ) as mock_cfg,
        patch("charlie_work.fleet_dispatch.runtime_paths") as mock_paths,
        patch("charlie_work.fleet_dispatch.GitHub") as mock_gh,
        patch("charlie_work.fleet_dispatch.count_fleet_runners", return_value=(0, 0, [])),
        patch("charlie_work.fleet_dispatch.observe_runner_pool", return_value=MagicMock()),
        patch("charlie_work.fleet_dispatch.is_in_cooldown", return_value=False),
        patch("charlie_work.fleet_dispatch.is_pool_idle_for_minutes", return_value=False),
        patch("charlie_work.fleet_dispatch.decide_autoscale") as mock_decide,
        caplog.at_level(logging.INFO, logger="charlie_work.fleet_dispatch"),
    ):
        mock_decide.return_value = ScaleDecision(action=ScaleAction.NONE, count=0, reason="t")
        events = _run_fleet_autoscale_prologue(str(fleet_dir), global_config, False)

    assert events == []
    mock_cfg.assert_not_called()
    mock_paths.assert_not_called()
    mock_gh.assert_not_called()
    assert "no repo with runner_scaling enabled found" in caplog.text


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_fleet_reap_sweep_skips_rootless_entry_never_sweeps_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    _supervisor_cwd(tmp_path, monkeypatch)
    live_root = tmp_path / "live"
    live_root.mkdir()
    fleet_dir = tmp_path / "fleet"
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/rootless": _rootless_entry(root_value),
            "owner/live": {"repo_root": str(live_root)},
        },
    )

    app = MagicMock()
    app._run_review_reap_sweeps.return_value = {
        "verdict_result": {"recorded": [], "missed": []},
        "reconciled_verdicts": [],
        "stalled": [],
        "reaped_checkouts": [],
        "orphaned_checkouts": [],
    }

    with (
        patch("charlie_work.registered_repos.load_layered_config") as mock_cfg,
        patch("charlie_work.fleet_lanes.runtime_paths") as mock_paths,
        patch("charlie_work.fleet_lanes.GitHub"),
        patch("charlie_work.fleet_lanes.OrchestratorApp", return_value=app) as mock_app,
    ):
        mock_cfg.return_value = OrchestratorConfig()
        mock_paths.side_effect = _per_repo_runtime_paths
        results = _run_fleet_reap_sweep(fleet_dir_override=str(fleet_dir))

    assert set(results) == {"owner/live"}
    assert mock_cfg.call_count == 1
    assert mock_cfg.call_args.args[0] == live_root
    mock_app.assert_called_once()
    assert mock_app.call_args.args[0] == live_root
    app._run_review_reap_sweeps.assert_called_once()
