from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from charlie_work import layout

_STATE_ROOT_HELPERS: list[object] = [
    pytest.param(layout.state_file_path, ("state.json",), id="state_file_path"),
    pytest.param(layout.supervisor_lock_path, ("supervisor.lock",), id="supervisor_lock_path"),
    pytest.param(layout.pending_sync_path, ("pending-sync.json",), id="pending_sync_path"),
    pytest.param(layout.worktrees_dir, ("worktrees",), id="worktrees_dir"),
    pytest.param(layout.dispatches_dir, ("dispatches",), id="dispatches_dir"),
    pytest.param(
        layout.sessions_dir_default, ("dispatches", "sessions"), id="sessions_dir_default"
    ),
    pytest.param(layout.reviews_dir_default, ("dispatches", "reviews"), id="reviews_dir_default"),
    pytest.param(
        layout.notify_digest_default, ("notify", "digest.jsonl"), id="notify_digest_default"
    ),
]


@pytest.mark.parametrize("helper, expected_parts", _STATE_ROOT_HELPERS)
def test_state_root_helper_composes_under_given_root(
    tmp_path: Path,
    helper: Callable[[Path], Path],
    expected_parts: tuple[str, ...],
) -> None:
    root = tmp_path / "some-state-root"
    result = helper(root)
    assert result == root.joinpath(*expected_parts)
    assert result.is_relative_to(root)


def test_default_state_root_is_repo_root_slash_var_charlie_work(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    assert layout.default_state_root(repo_root) == repo_root / ".var" / "charlie-work"


def test_default_state_root_consistent_with_DEFAULT_STATE_DIR(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    assert layout.default_state_root(repo_root) == repo_root / Path(layout.DEFAULT_STATE_DIR)


def test_supervisor_lock_path_matches_historical_literal(tmp_path: Path) -> None:
    root = tmp_path / "root"
    assert layout.supervisor_lock_path(root) == root / "supervisor.lock"


def test_worktrees_dir_matches_historical_literal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    assert (
        layout.worktrees_dir(layout.default_state_root(repo))
        == repo / ".var" / "charlie-work" / "worktrees"
    )


def test_reviews_dir_default_matches_historical_literal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    assert (
        layout.reviews_dir_default(layout.default_state_root(repo))
        == repo / ".var" / "charlie-work" / "dispatches" / "reviews"
    )


def test_sessions_dir_default_matches_historical_literal(tmp_path: Path) -> None:
    root = tmp_path / "root"
    assert layout.sessions_dir_default(root) == root / "dispatches" / "sessions"


def test_pending_sync_path_matches_historical_literal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    assert (
        layout.pending_sync_path(layout.default_state_root(repo))
        == repo / ".var" / "charlie-work" / "pending-sync.json"
    )


def test_notify_digest_default_matches_historical_literal(tmp_path: Path) -> None:
    root = tmp_path / "root"
    assert layout.notify_digest_default(root) == root / "notify" / "digest.jsonl"


def test_gh_config_dir_matches_historical_literal(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    assert layout.gh_config_dir(worktree) == worktree / ".var" / "gh-config"


def test_worker_tmp_dir_matches_historical_literal(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    assert layout.worker_tmp_dir(worktree) == worktree / ".var" / "worker-tmp"


def test_worker_tmp_dir_is_keyed_on_worktree_not_state_dir(tmp_path: Path) -> None:
    worktree = tmp_path / "some-worktree"
    result = layout.worker_tmp_dir(worktree)
    assert result.is_relative_to(worktree)
    assert result != worktree
    shared_state_root = layout.default_state_root(worktree)
    assert result != shared_state_root
    assert not result.is_relative_to(shared_state_root)


def test_gh_config_dir_is_keyed_on_worktree_not_state_dir(tmp_path: Path) -> None:
    worktree = tmp_path / "some-worktree"
    result = layout.gh_config_dir(worktree)
    assert "charlie-work" not in result.parts


_FLEET_DIR_HELPERS: list[object] = [
    pytest.param(layout.global_config_path, "config.yaml", id="global_config_path"),
    pytest.param(layout.fleet_registry_path, "fleet.json", id="fleet_registry_path"),
    pytest.param(layout.fleet_lock_path, "fleet.lock", id="fleet_lock_path"),
    pytest.param(
        layout.fleet_supervisor_lock_path,
        "fleet-supervisor.lock",
        id="fleet_supervisor_lock_path",
    ),
    pytest.param(layout.dashboard_db_path, "dashboard.db", id="dashboard_db_path"),
    pytest.param(
        layout.notify_health_state_path,
        "notify_health_state.json",
        id="notify_health_state_path",
    ),
]


@pytest.mark.parametrize("helper, expected_filename", _FLEET_DIR_HELPERS)
def test_fleet_dir_helper_honours_explicit_override(
    tmp_path: Path,
    helper: Callable[..., Path],
    expected_filename: str,
) -> None:
    override_dir = tmp_path / "fleet-override"
    result = helper(override=str(override_dir))
    assert result == override_dir / expected_filename


@pytest.mark.parametrize("helper, expected_filename", _FLEET_DIR_HELPERS)
def test_fleet_dir_helper_honours_env_var_when_no_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    helper: Callable[..., Path],
    expected_filename: str,
) -> None:
    env_dir = tmp_path / "fleet-env"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(env_dir))
    result = helper()
    assert result == env_dir / expected_filename


def test_per_repo_and_fleet_wide_supervisor_locks_are_distinct(tmp_path: Path) -> None:
    assert layout.SUPERVISOR_LOCK_FILENAME != layout.FLEET_SUPERVISOR_LOCK_FILENAME

    shared_dir = tmp_path / "shared-dir"
    per_repo = layout.supervisor_lock_path(shared_dir)
    fleet_wide = layout.fleet_supervisor_lock_path(override=str(shared_dir))
    assert per_repo != fleet_wide
