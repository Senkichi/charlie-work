from __future__ import annotations

import json
import json as _json

import pytest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from _fleet_dispatch_fixtures import (
    _active_fleet_result,
    _drained_fleet_result,
    _make_ci_fleet_git_repo,
    _make_fleet_json,
    _make_repo,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from charlie_work import layout
from charlie_work.config import RuntimeConfig
from charlie_work.fleet_dispatch import (
    FleetLocalSnapshot,
    _fleet_has_configured_repos,
    _has_fleet_delta,
    _is_fleet_pass_active,
    _lane_failure_state_path,
    _ci_fleet_worktree_dirty as _real_ci_fleet_worktree_dirty,
    _take_fleet_snapshot,
)
from charlie_work.subprocess_runner import RunResult
from charlie_work.fleet_registry import count_fleet_runners
from charlie_work.registered_repos import parse_registry
from charlie_work.github import GitHubError


def test_ci_fleet_guard_clean_src_tree_is_inert(tmp_path: Path) -> None:
    repo = _make_ci_fleet_git_repo(tmp_path)
    module_file = repo / "src" / "ci_fleet" / "__init__.py"

    check = _real_ci_fleet_worktree_dirty(module_file)

    assert check.is_dirty is False
    assert check.repo_root == repo
    assert check.dirty_paths == ()


def test_ci_fleet_guard_detects_dirty_src_tree(tmp_path: Path) -> None:
    repo = _make_ci_fleet_git_repo(tmp_path)
    module_file = repo / "src" / "ci_fleet" / "__init__.py"
    (repo / "src" / "ci_fleet" / "planner.py").write_text("x = 1", encoding="utf-8")

    check = _real_ci_fleet_worktree_dirty(module_file)

    assert check.is_dirty is True
    assert check.repo_root == repo
    assert check.dirty_paths
    assert any("planner.py" in p for p in check.dirty_paths)


def test_ci_fleet_guard_editable_install_outside_site_packages_still_checked(
    tmp_path: Path,
) -> None:
    repo = _make_ci_fleet_git_repo(tmp_path)
    module_file = repo / "src" / "ci_fleet" / "__init__.py"
    (repo / "src" / "ci_fleet" / "planner.py").write_text("x = 1", encoding="utf-8")

    check = _real_ci_fleet_worktree_dirty(module_file)

    assert check.is_dirty is True
    assert check.repo_root == repo
    assert any("planner.py" in p for p in check.dirty_paths)


def test_ci_fleet_guard_git_failure_is_inert(tmp_path: Path, monkeypatch: Any) -> None:
    repo = _make_ci_fleet_git_repo(tmp_path)
    module_file = repo / "src" / "ci_fleet" / "__init__.py"

    def _failing_git(*, cwd, timeout_seconds):  # pragma: no cover
        return RunResult(
            returncode=1,
            stdout="",
            stderr="git exploded",
            error="git exploded",
        )

    def _failing_run_captured(
        command: list[str], *, cwd: Path | str, timeout_seconds: int
    ) -> RunResult:
        return _failing_git(cwd=cwd, timeout_seconds=timeout_seconds)

    monkeypatch.setattr("charlie_work.fleet_dispatch.run_captured", _failing_run_captured)

    check = _real_ci_fleet_worktree_dirty(module_file)

    assert check.is_dirty is False
    assert check.repo_root == repo
    assert "git status failed" in (check.reason or "")


def test_ci_fleet_guard_no_git_is_inert(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg" / "ci_fleet"
    pkg.mkdir(parents=True)
    module_file = pkg / "__init__.py"
    module_file.write_text("# installed wheel", encoding="utf-8")

    check = _real_ci_fleet_worktree_dirty(module_file)

    assert check.is_dirty is False
    assert check.repo_root is None
    assert check.dirty_paths == ()


def test_ci_fleet_guard_wheel_in_venv_nested_in_worktree_is_inert(
    tmp_path: Path,
) -> None:
    worktree = _make_ci_fleet_git_repo(tmp_path)
    unrelated_src = worktree / "src" / "charlie_work" / "config.py"
    unrelated_src.parent.mkdir(parents=True, exist_ok=True)
    unrelated_src.write_text("x = 1", encoding="utf-8")

    wheel_pkg = worktree / ".venv" / "Lib" / "site-packages" / "ci_fleet"
    wheel_pkg.mkdir(parents=True)
    module_file = wheel_pkg / "__init__.py"
    module_file.write_text("# wheel install", encoding="utf-8")

    check = _real_ci_fleet_worktree_dirty(module_file)

    assert check.is_dirty is False
    assert check.repo_root is None
    assert check.dirty_paths == ()
    assert "site-packages" in (check.reason or "")


@patch("charlie_work.fleet_registry._load_registry")
@patch("charlie_work.fleet_registry.GitHub")
def test_count_fleet_runners_propagates_runtime_config(
    mock_gh_class: MagicMock,
    mock_load_registry: MagicMock,
    tmp_path: Path,
) -> None:
    """count_fleet_runners passes the caller's RuntimeConfig to every GitHub client."""
    repo_root = tmp_path / "repo1"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": str(repo_root),
                "config_path": str(repo_root / "orchestrator.config.yaml"),
            }
        }
    }
    mock_load_registry.return_value = registry

    mock_gh = MagicMock()
    mock_gh.self_hosted_runners.return_value = {"runners": [{"busy": False}, {"busy": True}]}
    mock_gh_class.return_value = mock_gh

    runtime = RuntimeConfig(gh_max_retries=7, gh_retry_base_seconds=0.5)
    total, busy, skipped = count_fleet_runners(str(tmp_path / "fleet"), runtime=runtime)

    assert total == 2
    assert busy == 1
    assert skipped == []
    mock_gh_class.assert_called_once_with(repo_root=repo_root, runtime=runtime)


@patch("charlie_work.fleet_registry._load_registry")
@patch("charlie_work.fleet_registry.GitHub")
def test_count_fleet_runners_skips_repo_on_unreadable_response(
    mock_gh_class: MagicMock,
    mock_load_registry: MagicMock,
    tmp_path: Path,
) -> None:
    """Issue #756: a repo whose runner query is unreadable (the
    self-hosted-runners read raises GitHubError, e.g. because the boundary
    raises on empty-stdout-success) must land in skipped_repos, not silently contribute
    0 to total_runners/total_busy_runners."""
    repo_root = tmp_path / "repo1"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": str(repo_root),
                "config_path": str(repo_root / "orchestrator.config.yaml"),
            }
        }
    }
    mock_load_registry.return_value = registry

    mock_gh = MagicMock()
    mock_gh.self_hosted_runners.side_effect = GitHubError(
        "gh exited 0 with empty stdout for command: gh api ...; "
        "cannot distinguish an empty result from an unreadable one"
    )
    mock_gh_class.return_value = mock_gh

    total, busy, skipped = count_fleet_runners(str(tmp_path / "fleet"))

    assert total == 0
    assert busy == 0
    assert skipped == ["owner/repo1"]


def test_fleet_has_configured_repos_false_with_empty_registry(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    _make_fleet_json(tmp_path, fleet_dir, {})
    assert _fleet_has_configured_repos(str(fleet_dir), None) is False


def test_fleet_has_configured_repos_false_with_no_registry_file(tmp_path: Path) -> None:
    assert _fleet_has_configured_repos(str(tmp_path / "never-written"), None) is False


def test_fleet_has_configured_repos_true_with_registered_repo(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    _make_fleet_json(tmp_path, fleet_dir, {"owner/repo": {"repo_root": str(tmp_path / "repo")}})
    assert _fleet_has_configured_repos(str(fleet_dir), None) is True


def test_is_fleet_pass_active_false_when_drained() -> None:
    assert _is_fleet_pass_active(_drained_fleet_result()) is False


def test_is_fleet_pass_active_true_on_dispatch() -> None:
    assert _is_fleet_pass_active(_active_fleet_result()) is True


def test_lane_failure_state_path_falls_back_to_default_without_registry_entry(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    entry: dict[str, Any] = {"repo_root": str(repo_root)}

    result = _lane_failure_state_path(repo_root, entry)

    assert result == layout.state_file_path(layout.default_state_root(repo_root))


def test_lane_failure_state_path_prefers_registry_state_dir(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    recorded_state_dir = tmp_path / "custom-state"
    entry = {"repo_root": str(repo_root), "state_dir": str(recorded_state_dir)}

    result = _lane_failure_state_path(repo_root, entry)

    assert result == layout.state_file_path(recorded_state_dir)


def test_probe_fleet_watchdog_parses_enabled_state() -> None:
    from charlie_work.fleet_dispatch import probe_fleet_watchdog

    enabled_output = (
        "TaskName:                             \\charlie-fleet-pass\n"
        "Status:                               Ready\n"
        "Scheduled Task State:                 Enabled\n"
        "Last Result:                          0\n"
    )
    disabled_output = (
        "TaskName:                             \\charlie-fleet-pass\n"
        "Status:                               Disabled\n"
        "Scheduled Task State:                 Disabled\n"
    )

    calls = iter([enabled_output, disabled_output])

    def _runner_seq(command, *, cwd, timeout_seconds):
        return RunResult(returncode=0, stdout=next(calls), stderr="")

    with patch("charlie_work.fleet_dispatch.sys") as mock_sys:
        mock_sys.platform = "win32"
        probe = probe_fleet_watchdog(run_command=_runner_seq)
    assert probe.armed is True
    assert "Enabled" in probe.detail

    with patch("charlie_work.fleet_dispatch.sys") as mock_sys:
        mock_sys.platform = "win32"
        probe = probe_fleet_watchdog(run_command=_runner_seq)
    assert probe.armed is False
    assert "Disabled" in probe.detail


def test_probe_fleet_watchdog_unknown_on_missing_field_and_non_windows() -> None:
    from charlie_work.fleet_dispatch import probe_fleet_watchdog

    with patch("charlie_work.fleet_dispatch.sys") as mock_sys:
        mock_sys.platform = "win32"
        probe = probe_fleet_watchdog(
            run_command=lambda command, *, cwd, timeout_seconds: RunResult(
                returncode=0, stdout="TaskName: \\charlie-fleet-pass\n", stderr=""
            )
        )
    assert probe.armed is None

    with patch("charlie_work.fleet_dispatch.sys") as mock_sys:
        mock_sys.platform = "win32"
        probe = probe_fleet_watchdog(
            run_command=lambda command, *, cwd, timeout_seconds: RunResult(
                returncode=1, stdout="", stderr="task not found", error="command exited 1"
            )
        )
    assert probe.armed is None

    with patch("charlie_work.fleet_dispatch.sys") as mock_sys:
        mock_sys.platform = "linux"
        probe = probe_fleet_watchdog()
    assert probe.armed is None


def test_select_repos_all_sorted_by_last_seen() -> None:
    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": "/path/to/repo1",
                "last_seen": "2026-07-07T10:00:00Z",
            },
            "owner/repo2": {
                "repo_root": "/path/to/repo2",
                "last_seen": "2026-07-07T09:00:00Z",
            },
            "owner/repo3": {
                "repo_root": "/path/to/repo3",
                "last_seen": "2026-07-07T11:00:00Z",
            },
        }
    }

    selected = parse_registry(
        json.dumps(registry), path=Path("fleet.json"), fleet_dir_override=None
    ).select(None)

    assert [repo.key for repo in selected] == ["owner/repo2", "owner/repo1", "owner/repo3"]


def test_select_repos_empty_registry() -> None:
    registry = {"repos": {}}

    selected = parse_registry(
        json.dumps(registry), path=Path("fleet.json"), fleet_dir_override=None
    ).select(None)

    assert selected == ()


def test_select_repos_explicit_subset() -> None:
    registry = {
        "repos": {
            "owner/repo1": {"repo_root": "/path/to/repo1", "last_seen": "2026-07-07T10:00:00Z"},
            "owner/repo2": {"repo_root": "/path/to/repo2", "last_seen": "2026-07-07T09:00:00Z"},
            "owner/repo3": {"repo_root": "/path/to/repo3", "last_seen": "2026-07-07T11:00:00Z"},
        }
    }

    selected = parse_registry(
        json.dumps(registry), path=Path("fleet.json"), fleet_dir_override=None
    ).select(("owner/repo3", "owner/repo1"))

    assert [repo.key for repo in selected] == ["owner/repo3", "owner/repo1"]


def test_select_repos_explicit_subset_skips_missing() -> None:
    registry = {
        "repos": {
            "owner/repo1": {"repo_root": "/path/to/repo1", "last_seen": "2026-07-07T10:00:00Z"},
            "owner/repo2": {"repo_root": "/path/to/repo2", "last_seen": "2026-07-07T09:00:00Z"},
        }
    }

    selected = parse_registry(
        json.dumps(registry), path=Path("fleet.json"), fleet_dir_override=None
    ).select(("owner/repo3", "owner/repo1"))

    assert [repo.key for repo in selected] == ["owner/repo1"]


def test_select_repos_without_last_seen_goes_last() -> None:
    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": "/path/to/repo1",
                "last_seen": "2026-07-07T10:00:00Z",
            },
            "owner/repo2": {
                "repo_root": "/path/to/repo2",
            },
            "owner/repo3": {
                "repo_root": "/path/to/repo3",
                "last_seen": "2026-07-07T09:00:00Z",
            },
        }
    }

    selected = parse_registry(
        json.dumps(registry), path=Path("fleet.json"), fleet_dir_override=None
    ).select(None)

    assert [repo.key for repo in selected] == ["owner/repo3", "owner/repo1", "owner/repo2"]


def test_take_fleet_snapshot_detects_delta_with_devin_sessions_dir_override(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo = _make_repo(tmp_path, "repo", api_worker=None)

    (fleet_dir / "config.yaml").write_text(
        "devin:\n  sessions_dir: custom-sessions\n",
        encoding="utf-8",
    )

    custom_sessions = repo / "custom-sessions"
    custom_sessions.mkdir(parents=True)
    (custom_sessions / "issue-1.json").write_text(
        _json.dumps({"dummy": "sidecar"}), encoding="utf-8"
    )

    repos_map = {
        "owner/repo": {
            "repo_root": str(repo),
            "config_path": str(repo / "orchestrator.config.yaml"),
            "state_dir": str(repo / ".var" / "charlie-work"),
        }
    }
    _make_fleet_json(tmp_path, fleet_dir, repos_map)

    before = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    (custom_sessions / "issue-2.json").write_text(
        _json.dumps({"dummy": "sidecar"}), encoding="utf-8"
    )

    after = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    assert _has_fleet_delta(before, after) is True


def test_take_fleet_snapshot_detects_delta_on_worker_outcome_file(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo = _make_repo(tmp_path, "repo", api_worker=None)

    worktrees_dir = repo / ".var" / "charlie-work" / "worktrees"
    wt_dir = worktrees_dir / "agent-issue-1-x"
    wt_dir.mkdir(parents=True)

    repos_map = {
        "owner/repo": {
            "repo_root": str(repo),
            "config_path": str(repo / "orchestrator.config.yaml"),
            "state_dir": str(repo / ".var" / "charlie-work"),
        }
    }
    _make_fleet_json(tmp_path, fleet_dir, repos_map)

    before = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    (wt_dir / ".worker-outcome.json").write_text(
        _json.dumps({"push_succeeded": True, "pr_created": False}), encoding="utf-8"
    )

    after = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    assert _has_fleet_delta(before, after) is True


def test_take_fleet_snapshot_skips_repo_with_malformed_config(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo = _make_repo(tmp_path, "repo", api_worker=None)

    (repo / "orchestrator.config.yaml").write_text(
        "devin:\n  sessions_dir: [unclosed\n",
        encoding="utf-8",
    )

    repos_map = {
        "owner/repo": {
            "repo_root": str(repo),
            "config_path": str(repo / "orchestrator.config.yaml"),
            "state_dir": str(repo / ".var" / "charlie-work"),
        }
    }
    _make_fleet_json(tmp_path, fleet_dir, repos_map)

    result = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    assert isinstance(result, FleetLocalSnapshot)


def test_take_fleet_snapshot_skips_repo_with_null_repo_root(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo = _make_repo(tmp_path, "repo", api_worker=None)

    repos_map = {
        "owner/repo": {
            "repo_root": None,
            "config_path": str(repo / "orchestrator.config.yaml"),
            "state_dir": str(repo / ".var" / "charlie-work"),
        }
    }
    _make_fleet_json(tmp_path, fleet_dir, repos_map)

    with patch("charlie_work.fleet_dispatch._snapshot_config") as mock_snapshot_config:
        result = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    assert isinstance(result, FleetLocalSnapshot)
    mock_snapshot_config.assert_not_called()


def test_idle_fleet_snapshot_parses_config_once_until_a_layer_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import fleet_dispatch

    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo = _make_repo(tmp_path, "repo", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/repo": {
                "repo_root": str(repo),
                "config_path": str(repo / "orchestrator.config.yaml"),
                "state_dir": str(repo / ".var" / "charlie-work"),
            }
        },
    )
    real_load = fleet_dispatch.load_layered_config
    loads: list[Path] = []

    def counting_load(root: Path, *args: Any, **kwargs: Any) -> Any:
        loads.append(root)
        return real_load(root, *args, **kwargs)

    monkeypatch.setattr(fleet_dispatch, "load_layered_config", counting_load)
    fleet_dispatch._SNAPSHOT_CONFIG_CACHE.clear()

    first = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))
    for _ in range(5):
        assert (
            _has_fleet_delta(first, _take_fleet_snapshot(fleet_dir_override=str(fleet_dir)))
            is False
        )
    assert len(loads) == 1

    (fleet_dir / "config.yaml").write_text("devin:\n  sessions_dir: other\n", encoding="utf-8")
    _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))
    assert len(loads) == 2


def test_snapshot_config_cache_sees_a_same_size_same_mtime_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from charlie_work import fleet_dispatch

    repo = _make_repo(tmp_path, "repo", api_worker=None)
    layer = repo / "orchestrator.config.yaml"
    before = layer.stat()
    loads: list[Path] = []
    real_load = fleet_dispatch.load_layered_config

    def counting_load(root: Path, *args: Any, **kwargs: Any) -> Any:
        loads.append(root)
        return real_load(root, *args, **kwargs)

    monkeypatch.setattr(fleet_dispatch, "load_layered_config", counting_load)
    fleet_dispatch._SNAPSHOT_CONFIG_CACHE.clear()
    fleet_dispatch._snapshot_config(repo, None, None)
    fleet_dispatch._snapshot_config(repo, None, None)
    assert len(loads) == 1

    swap = repo / "swap.yaml"
    swap.write_bytes(layer.read_bytes())
    os.utime(swap, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(swap, layer)
    after = layer.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)

    fleet_dispatch._snapshot_config(repo, None, None)
    assert len(loads) == 2


def test_stale_entry_prune_lives_in_fleet_registry_touch() -> None:
    from charlie_work import fleet_dispatch, fleet_registry_touch

    assert (
        fleet_dispatch._prune_stale_registry_entries
        is fleet_registry_touch._prune_stale_registry_entries
    )
    assert (
        fleet_dispatch._parse_registry_timestamp is fleet_registry_touch._parse_registry_timestamp
    )
    assert (
        fleet_dispatch._prune_stale_registry_entries.__module__
        == "charlie_work.fleet_registry_touch"
    )
