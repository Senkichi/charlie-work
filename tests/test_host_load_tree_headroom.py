from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from charlie_work import host_load, quiesce
from charlie_work.config import (
    ConfigError,
    DevinConfig,
    DispatchConfig,
    OrchestratorConfig,
    build_config_from_data,
)
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def _proc(pid: int, ppid: int, command_line: str, name: str = "") -> quiesce.ProcessInfo:
    return quiesce.ProcessInfo(pid=pid, ppid=ppid, name=name, command_line=command_line)


def _lister(
    *procs: quiesce.ProcessInfo, error: str | None = None
) -> tuple[tuple[quiesce.ProcessInfo, ...], str | None]:
    return tuple(procs), error


def _patch_procs(monkeypatch: pytest.MonkeyPatch, *procs: quiesce.ProcessInfo) -> None:
    monkeypatch.setattr(host_load, "list_host_processes", lambda: _lister(*procs))


def _xdist_snapshot(*widths: int) -> list[quiesce.ProcessInfo]:
    procs: list[quiesce.ProcessInfo] = []
    for i, width in enumerate(widths):
        root = 100 + i * 100
        launcher = 50 + i
        procs.append(
            _proc(
                launcher,
                1,
                f"devin --prompt-file /repo/.var/charlie-work/dispatches/s{i}/prompt.md --print",
            )
        )
        procs.append(_proc(root, launcher, "uv run --extra dev pytest -n 6 -q --tb=short"))
        procs += [_proc(root + 1 + j, root, "python -u -c xdist") for j in range(width)]
    return procs


def _build_app(
    tmp_path: Path, *, trees_max: int, processes_max: int = 0, **kwargs: Any
) -> OrchestratorApp:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            host_load_max_pytest_processes=processes_max,
            host_load_max_pytest_trees=trees_max,
            default_limit=5,
            **kwargs,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return OrchestratorApp(tmp_path, paths, config, FakeGitHub())


def test_default_config_does_not_clamp_three_xdist_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    _patch_procs(monkeypatch, *_xdist_snapshot(6, 6, 5))

    config = OrchestratorConfig(dispatch=DispatchConfig(), devin=DevinConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    result = app._apply_concurrency_governor(5)

    assert result.host_load_max_pytest_processes == 48
    assert result.host_load_max_pytest_trees == 8
    assert result.host_load_pytest_trees == 3
    assert result.host_load_pytest_processes == 20
    assert result.dispatch_limit == 5
    assert result.clamped is False
    assert result.clamped_by is None


def test_default_config_does_not_clamp_two_suites_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    _patch_procs(monkeypatch, *_xdist_snapshot(8, 8))

    config = OrchestratorConfig(dispatch=DispatchConfig(), devin=DevinConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    result = app._apply_concurrency_governor(5)

    assert result.dispatch_limit == 5
    assert result.clamped is False
    assert result.clamped_by is None


def test_tree_cap_clamps_by_headroom_not_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch, *_xdist_snapshot(7, 7, 7, 7, 7))
    app = _build_app(tmp_path, trees_max=6)

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_trees == 5
    assert result.dispatch_limit == 1
    assert result.clamped is True
    assert result.clamped_by == "host_load"


def test_tree_cap_at_capacity_clamps_to_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch, *_xdist_snapshot(7, 7, 7))
    app = _build_app(tmp_path, trees_max=3)

    result = app._apply_concurrency_governor(5)

    assert result.dispatch_limit == 0
    assert result.clamped is True
    assert result.clamped_by == "host_load"


def test_tree_cap_does_not_clamp_below_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch, *_xdist_snapshot(7, 7))
    app = _build_app(tmp_path, trees_max=8)

    result = app._apply_concurrency_governor(5)

    assert result.dispatch_limit == 5
    assert result.clamped is False
    assert result.clamped_by is None


def test_tree_cap_bounds_per_pass_launches_on_idle_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch)
    app = _build_app(tmp_path, trees_max=4)

    result = app._apply_concurrency_governor(10)

    assert result.dispatch_limit == 4
    assert result.clamped is True
    assert result.clamped_by == "host_load"


def test_tree_headroom_event_carries_both_readings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch, *_xdist_snapshot(7, 7, 7, 7, 7))
    app = _build_app(tmp_path, trees_max=6)

    app._apply_concurrency_governor(5)

    events = query_events(app.paths.state_file, kind="dispatch_backpressure")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["clamped_by"] == "host_load"
    assert payload["host_load_term"] == "pytest_trees"
    assert payload["host_load_pytest_trees"] == 5
    assert payload["host_load_pytest_processes"] == 40
    assert payload["host_load_max_pytest_trees"] == 6
    assert payload["host_load_max_pytest_processes"] == 0
    assert payload["requested_limit"] == 5
    assert payload["clamped_limit"] == 1


def test_tree_cap_dry_run_clamps_but_suppresses_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch, *_xdist_snapshot(7, 7, 7))
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=3,
            default_limit=5,
        ),
        devin=DevinConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub(), dry_run=True)

    result = app._apply_concurrency_governor(5)

    assert result.dispatch_limit == 0
    assert result.clamped is True
    assert result.clamped_by == "host_load"
    assert query_events(app.paths.state_file, kind="dispatch_backpressure") == []


def test_process_brake_dominates_tree_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    procs = [
        _proc(100, 1, r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -n 64")
    ]
    procs += [_proc(110 + i, 100, "python -u -c xdist") for i in range(20)]
    _patch_procs(monkeypatch, *procs)
    app = _build_app(tmp_path, trees_max=8, processes_max=16)

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_trees == 1
    assert result.dispatch_limit == 0
    assert result.clamped_by == "host_load"
    events = query_events(app.paths.state_file, kind="dispatch_backpressure")
    assert events[0]["payload"]["host_load_term"] == "pytest_processes"


def test_probe_runs_when_only_tree_cap_armed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(host_load, "list_host_processes", lambda: calls.append(1) or _lister())
    app = _build_app(tmp_path, trees_max=4, processes_max=0)

    result = app._apply_concurrency_governor(5)

    assert calls == [1]
    assert result.host_load_enabled is True
    assert result.dispatch_limit == 4


def test_tree_knob_defaults_track_host_cpu_count() -> None:
    config = build_config_from_data({})
    assert config.dispatch.host_load_max_pytest_trees == (os.cpu_count() or 0) // 2


def test_tree_knob_accepts_int() -> None:
    config = build_config_from_data({"dispatch": {"host_load_max_pytest_trees": 4}})
    assert config.dispatch.host_load_max_pytest_trees == 4


def test_tree_knob_accepts_zero_as_kill_switch() -> None:
    config = build_config_from_data({"dispatch": {"host_load_max_pytest_trees": 0}})
    assert config.dispatch.host_load_max_pytest_trees == 0


@pytest.mark.parametrize("bad", ["4", 4.0, True])
def test_tree_knob_rejects_non_int(bad: object) -> None:
    with pytest.raises(
        ConfigError, match=r"^dispatch\.host_load_max_pytest_trees: expected int, got "
    ):
        build_config_from_data({"dispatch": {"host_load_max_pytest_trees": bad}})


def test_tree_knob_rejects_negative() -> None:
    with pytest.raises(
        ConfigError, match=r"^dispatch\.host_load_max_pytest_trees: expected >= 0, got -1$"
    ):
        build_config_from_data({"dispatch": {"host_load_max_pytest_trees": -1}})
