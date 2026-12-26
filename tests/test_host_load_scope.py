from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from charlie_work import fleet_registry, host_load, quiesce
from charlie_work.config import (
    ClaudeCodeConfig,
    DevinConfig,
    DispatchConfig,
    OrchestratorConfig,
)
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp

_STATE_MARKER = ".var/charlie-work"


def _proc(pid: int, ppid: int, command_line: str, name: str = "") -> quiesce.ProcessInfo:
    return quiesce.ProcessInfo(pid=pid, ppid=ppid, name=name, command_line=command_line)


def _procs(*procs: quiesce.ProcessInfo) -> tuple[quiesce.ProcessInfo, ...]:
    return tuple(procs)


def _lister(
    *procs: quiesce.ProcessInfo, error: str | None = None
) -> tuple[tuple[quiesce.ProcessInfo, ...], str | None]:
    return tuple(procs), error


def _patch_procs(monkeypatch: pytest.MonkeyPatch, *procs: quiesce.ProcessInfo) -> None:
    monkeypatch.setattr(host_load, "list_host_processes", lambda: _lister(*procs))


def _ci_runner_tree(
    root_pid: int = 400, launcher_pid: int = 300, workers: int = 8
) -> list[quiesce.ProcessInfo]:
    return [
        _proc(launcher_pid, 1, r"C:\actions-runners\swole-2\_work\_tool\Runner.Worker.exe"),
        _proc(
            root_pid,
            launcher_pid,
            r"C:\actions-runners\swole-2\_work\mdls\mdls\.venv\Scripts\pytest.exe -n auto",
        ),
        *[_proc(root_pid + 10 + i, root_pid, "python -u -c xdist") for i in range(workers)],
    ]


def _build_app(
    tmp_path: Path,
    *,
    host_load_max: int = 0,
    trees_max: int = 0,
    fleet_dir_override: str | None = None,
    worktrees_dir: str | None = None,
    **dispatch_kwargs: Any,
) -> OrchestratorApp:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(
            host_load_max_pytest_processes=host_load_max,
            host_load_max_pytest_trees=trees_max,
            default_limit=5,
            **dispatch_kwargs,
        ),
        devin=DevinConfig(),
        claude_code=ClaudeCodeConfig(worktrees_dir=worktrees_dir),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return OrchestratorApp(
        tmp_path, paths, config, FakeGitHub(), fleet_dir_override=fleet_dir_override
    )


def test_scoped_load_excludes_ci_runner_tree() -> None:
    load = host_load.pytest_tree_load(
        _procs(*_ci_runner_tree()),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(0, 0)


def test_scoped_load_counts_managed_worktree_tree() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(
                100,
                1,
                r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -n 2",
            ),
            _proc(101, 100, "python -u -c w"),
            _proc(102, 100, "python -u -c w"),
        ),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=3)


def test_scoped_load_attributes_pathless_root_via_ancestor() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(
                50,
                1,
                "devin --prompt-file /repo/.var/charlie-work/dispatches/s1/prompt.md --print",
            ),
            _proc(60, 50, "uv run --extra dev pytest -q"),
            _proc(61, 60, "python -u -c w"),
        ),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=2)


def test_scoped_load_ancestor_walk_spans_multiple_hops() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(50, 1, "devin --prompt-file /repo/.var/charlie-work/dispatches/s1/p.md"),
            _proc(55, 50, "bash worker-entry.sh"),
            _proc(58, 55, "bash -c run-suite"),
            _proc(60, 58, "pytest -q"),
        ),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=1)


def test_scoped_load_counts_only_managed_trees_in_mixed_snapshot() -> None:
    procs = [
        *_ci_runner_tree(root_pid=400, launcher_pid=300, workers=50),
        _proc(
            100,
            1,
            r"C:\repo\.var\charlie-work\worktrees\wt-a\.venv\Scripts\pytest.exe -q",
        ),
        _proc(
            50,
            1,
            "devin --prompt-file /repo/.var/charlie-work/dispatches/s2/prompt.md --print",
        ),
        _proc(200, 50, "uv run pytest -n 2"),
        _proc(201, 200, "python -u -c w"),
    ]
    load = host_load.pytest_tree_load(procs, self_pid=999, scope_paths=(_STATE_MARKER,))
    assert load == host_load.HostLoad(pytest_tree_count=2, pytest_process_count=3)


def test_scoped_load_marker_requires_path_token_boundaries() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(
                100,
                1,
                r"C:\repo\.var\charlie-work-legacy\worktrees\wt\.venv\Scripts\pytest.exe -q",
            ),
            _proc(
                200,
                1,
                r"C:\repo2\my.var\charlie-work\wt\.venv\Scripts\pytest.exe -q",
            ),
        ),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(0, 0)


def test_scoped_load_caller_scope_path_attributes_override_layout() -> None:
    procs = _procs(
        _proc(50, 1, "devin --prompt-file /opt/charlie-state/dispatches/s1/p.md --print"),
        _proc(60, 50, "python -m pytest -q"),
    )
    assert host_load.pytest_tree_load(
        procs, self_pid=999, scope_paths=("/opt/charlie-state", _STATE_MARKER)
    ) == host_load.HostLoad(1, 1)
    assert host_load.pytest_tree_load(
        procs, self_pid=999, scope_paths=(_STATE_MARKER,)
    ) == host_load.HostLoad(0, 0)


def test_scoped_load_caller_scope_path_requires_boundary() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(60, 50, "python -m pytest -q"),
            _proc(50, 1, "devin --prompt-file /opt/charlie-state-extra/d/p.md --print"),
        ),
        self_pid=999,
        scope_paths=("/opt/charlie-state",),
    )
    assert load == host_load.HostLoad(0, 0)


def test_scoped_load_empty_scope_attributes_nothing() -> None:
    load = host_load.pytest_tree_load(
        _procs(_proc(100, 1, "pytest -q")),
        self_pid=999,
        scope_paths=(),
    )
    assert load == host_load.HostLoad(0, 0)


def test_unscoped_load_counts_everything() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(100, 1, "pytest -q"),
            *_ci_runner_tree(root_pid=400, launcher_pid=300, workers=2),
        ),
        self_pid=999,
        scope_paths=None,
    )
    assert load == host_load.HostLoad(pytest_tree_count=2, pytest_process_count=4)


def test_scoped_load_self_exclusion_still_applies() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(100, 1, r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -q"),
            _proc(101, 100, "python test_body"),
            _proc(200, 1, r"C:\repo\.var\charlie-work\worktrees\wt2\.venv\Scripts\pytest.exe -q"),
        ),
        self_pid=101,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=1)


def test_scoped_load_nested_roots_still_merge() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(
                500,
                1,
                r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -q",
            ),
            _proc(100, 500, "python -m pytest inner/"),
            _proc(
                600,
                1,
                r"C:\actions-runners\swole-1\_work\r\r\.venv\Scripts\pytest.exe -q",
            ),
        ),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=2)


def test_scoped_load_merged_tree_attributes_when_any_member_carries_path() -> None:
    load = host_load.pytest_tree_load(
        _procs(
            _proc(500, 1, r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -q"),
            _proc(100, 500, "python -m pytest inner/"),
            _proc(111, 100, "python -u -c inner_worker"),
        ),
        self_pid=999,
        scope_paths=(_STATE_MARKER,),
    )
    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=3)


def test_measure_host_load_excludes_unattributable_trees(tmp_path: Path) -> None:
    reading = host_load.measure_host_load(
        lister=lambda: _lister(*_ci_runner_tree()),
        self_pid=999,
        diagnostic_state_path=tmp_path / "state.json",
        diagnostic_repo="repo",
    )
    assert reading == host_load.HostLoad(0, 0)


def test_measure_host_load_builtin_marker_counts_default_layout(tmp_path: Path) -> None:
    reading = host_load.measure_host_load(
        lister=lambda: _lister(
            _proc(
                100,
                1,
                r"C:\other-repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -q",
            )
        ),
        self_pid=999,
        diagnostic_state_path=tmp_path / "state.json",
        diagnostic_repo="repo",
    )
    assert reading == host_load.HostLoad(1, 1)


def test_measure_host_load_caller_scope_paths_cover_overrides(tmp_path: Path) -> None:
    override_state = tmp_path / "custom-state"
    reading = host_load.measure_host_load(
        lister=lambda: _lister(
            _proc(
                100,
                1,
                f"{override_state}/worktrees/wt/.venv/Scripts/pytest.exe -q",
            )
        ),
        self_pid=999,
        scope_paths=(override_state,),
        diagnostic_state_path=tmp_path / "state.json",
        diagnostic_repo="repo",
    )
    assert reading == host_load.HostLoad(1, 1)


def test_measure_host_load_scoped_and_fail_open_unchanged(tmp_path: Path) -> None:
    reading = host_load.measure_host_load(
        lister=lambda: _lister(error="powershell exploded"),
        self_pid=999,
        scope_paths=(tmp_path / "state",),
        diagnostic_state_path=tmp_path / "state.json",
        diagnostic_repo="repo",
    )
    assert reading is None
    events = query_events(tmp_path / "state.json", kind="host_load_unavailable")
    assert len(events) == 1


def _write_fleet_registry(fleet_root: Path, repos: dict[str, Any]) -> None:
    fleet_root.mkdir(parents=True, exist_ok=True)
    (fleet_root / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


def test_registered_state_dirs_returns_entry_state_dirs(tmp_path: Path) -> None:
    fleet_root = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_root,
        {
            "owner/a": {"state_dir": str(tmp_path / "s1")},
            "owner/b": {"state_dir": str(tmp_path / "s2")},
            "owner/c": {},
            "owner/d": {"state_dir": ""},
            "owner/e": "not-a-dict",
        },
    )
    assert fleet_registry.registered_state_dirs(str(fleet_root)) == (
        tmp_path / "s1",
        tmp_path / "s2",
    )


def test_registered_state_dirs_missing_registry_is_empty(tmp_path: Path) -> None:
    assert fleet_registry.registered_state_dirs(str(tmp_path / "nope")) == ()


def test_registered_state_dirs_corrupt_registry_is_empty(tmp_path: Path) -> None:
    fleet_root = tmp_path / "fleet"
    fleet_root.mkdir()
    (fleet_root / "fleet.json").write_text("{ not json", encoding="utf-8")
    assert fleet_registry.registered_state_dirs(str(fleet_root)) == ()


def test_governor_does_not_clamp_on_ci_runner_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(monkeypatch, *_ci_runner_tree(workers=50))
    app = _build_app(tmp_path, host_load_max=8)

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_processes == 0
    assert result.host_load_pytest_trees == 0
    assert result.dispatch_limit == 5
    assert result.clamped is False
    assert query_events(app.paths.state_file, kind="dispatch_backpressure") == []


def test_governor_counts_only_managed_side_of_mixed_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    procs = [
        *_ci_runner_tree(workers=50),
        _proc(
            100,
            1,
            r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -n 2",
        ),
        _proc(101, 100, "python -u -c w"),
        _proc(102, 100, "python -u -c w"),
    ]
    _patch_procs(monkeypatch, *procs)
    app = _build_app(tmp_path, host_load_max=8)

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_processes == 3
    assert result.host_load_pytest_trees == 1
    assert result.dispatch_limit == 5
    assert result.clamped is False


def test_governor_process_brake_still_binds_on_managed_fan_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    procs = [
        _proc(
            100,
            1,
            r"C:\repo\.var\charlie-work\worktrees\wt\.venv\Scripts\pytest.exe -n 64",
        ),
        *[_proc(110 + i, 100, "python -u -c xdist") for i in range(20)],
    ]
    _patch_procs(monkeypatch, *procs)
    app = _build_app(tmp_path, host_load_max=16, trees_max=8)

    result = app._apply_concurrency_governor(5)

    assert result.dispatch_limit == 0
    assert result.clamped_by == "host_load"
    events = query_events(app.paths.state_file, kind="dispatch_backpressure")
    assert events[0]["payload"]["host_load_term"] == "pytest_processes"


def test_governor_attributes_via_fleet_registered_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_root = tmp_path / "fleet"
    override_state = tmp_path / "sibling-state"
    _write_fleet_registry(fleet_root, {"owner/sibling": {"state_dir": str(override_state)}})
    _patch_procs(
        monkeypatch,
        _proc(50, 1, f"devin --prompt-file {override_state}/dispatches/s1/p.md --print"),
        _proc(60, 50, "uv run pytest -q"),
    )
    app = _build_app(tmp_path, trees_max=1, fleet_dir_override=str(fleet_root))

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_trees == 1
    assert result.dispatch_limit == 0
    assert result.clamped_by == "host_load"


def test_governor_attributes_pathless_root_via_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_procs(
        monkeypatch,
        _proc(50, 1, "devin --prompt-file /repo/.var/charlie-work/dispatches/s1/p.md --print"),
        _proc(60, 50, "uv run pytest -q"),
    )
    app = _build_app(tmp_path, trees_max=1)

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_trees == 1
    assert result.dispatch_limit == 0
    assert result.clamped_by == "host_load"


def test_governor_attributes_via_worktrees_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_worktrees = Path(tmp_path.anchor) / "wt-outside-state"
    assert _STATE_MARKER not in str(override_worktrees).replace("\\", "/")
    _patch_procs(
        monkeypatch,
        _proc(
            100,
            1,
            f"{override_worktrees}/wt-a/.venv/Scripts/pytest.exe -n 2",
        ),
        _proc(101, 100, "python -u -c w"),
    )
    app = _build_app(tmp_path, trees_max=1, worktrees_dir=str(override_worktrees))

    result = app._apply_concurrency_governor(5)

    assert result.host_load_pytest_trees == 1
    assert result.host_load_pytest_processes == 2
    assert result.dispatch_limit == 0
    assert result.clamped_by == "host_load"
