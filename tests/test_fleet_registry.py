from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from _time_shift import shifted_datetime

from charlie_work.paths import runtime_paths


def test_touch_repo_dry_run_does_not_write_fleet_registry(tmp_path: Path) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    gh = FakeGitHub(repo_root=repo_root)
    fleet_dir = tmp_path / "fleet"

    registry = touch_repo(str(fleet_dir), repo_root, paths, gh, dry_run=True)

    assert registry == {"version": 1, "repos": {}}
    assert not (fleet_dir / "fleet.json").exists()


def test_touch_repo_dry_run_preserves_existing_registry(tmp_path: Path) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    gh = FakeGitHub(repo_root=repo_root)
    fleet_dir = tmp_path / "fleet"

    touch_repo(str(fleet_dir), repo_root, paths, gh)
    fleet_json = fleet_dir / "fleet.json"
    assert fleet_json.exists()
    original = json.loads(fleet_json.read_text(encoding="utf-8"))
    original_last_seen = original["repos"]["owner/repo"]["last_seen"]

    worktree_root = tmp_path / "worktree"
    worktree_root.mkdir(parents=True, exist_ok=True)
    worktree_paths = runtime_paths(worktree_root, ".var/charlie-work")
    gh_wt = FakeGitHub(repo_root=worktree_root)

    touch_repo(str(fleet_dir), worktree_root, worktree_paths, gh_wt, dry_run=True)

    after = json.loads(fleet_json.read_text(encoding="utf-8"))
    assert after == original
    assert after["repos"]["owner/repo"]["repo_root"] == str(repo_root)
    assert after["repos"]["owner/repo"]["last_seen"] == original_last_seen


def test_count_fleet_live_sessions_skips_vanished_repos(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)
    fleet_json = fleet_dir / "fleet.json"

    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()
    (repo1 / ".git").mkdir()
    (repo2 / ".git").mkdir()

    state1 = repo1 / ".var" / "charlie-work"
    state2 = repo2 / ".var" / "charlie-work"
    state1.mkdir(parents=True)
    state2.mkdir(parents=True)

    sessions1 = state1 / "dispatches" / "sessions"
    sessions2 = state2 / "dispatches" / "sessions"
    sessions1.mkdir(parents=True)
    sessions2.mkdir(parents=True)

    registry_data = {
        "version": 1,
        "repos": {
            "owner/repo1": {
                "repo_root": str(repo1),
                "name_with_owner": "owner/repo1",
                "config_path": str(repo1 / "orchestrator.config.yaml"),
                "state_dir": str(state1),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
            "owner/repo2": {
                "repo_root": str(repo2),
                "name_with_owner": "owner/repo2",
                "config_path": str(repo2 / "orchestrator.config.yaml"),
                "state_dir": str(state2),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
            "owner/vanished": {
                "repo_root": str(tmp_path / "vanished"),
                "name_with_owner": "owner/vanished",
                "config_path": str(tmp_path / "vanished" / "orchestrator.config.yaml"),
                "state_dir": str(tmp_path / "vanished" / ".var" / "charlie-work"),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
        },
    }
    fleet_json.write_text(json.dumps(registry_data), encoding="utf-8")

    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 0
    assert "owner/vanished" in skipped_repos
    assert len(skipped_repos) == 1


def test_count_fleet_live_sessions_reports_missing_sessions_dir(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)
    fleet_json = fleet_dir / "fleet.json"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    state = repo / ".var" / "charlie-work"
    state.mkdir(parents=True)

    registry_data = {
        "version": 1,
        "repos": {
            "owner/repo": {
                "repo_root": str(repo),
                "name_with_owner": "owner/repo",
                "config_path": str(repo / "orchestrator.config.yaml"),
                "state_dir": str(state),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
        },
    }
    fleet_json.write_text(json.dumps(registry_data), encoding="utf-8")
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 0
    assert "owner/repo" in skipped_repos
    assert len(skipped_repos) == 1


def test_count_fleet_live_sessions_respects_devin_sessions_dir_override(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)
    fleet_json = fleet_dir / "fleet.json"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    state = repo / ".var" / "charlie-work"
    state.mkdir(parents=True)

    custom_sessions = repo / "custom-sessions"
    custom_sessions.mkdir(parents=True)
    (custom_sessions / "issue-1.json").write_text(
        json.dumps(
            {
                "issue_number": 1,
                "branch": "main",
                "worktree_path": str(repo / "worktrees" / "issue-1"),
                "prompt_path": str(repo / "prompt.md"),
                "command": ["devin"],
                "pid": 1234,
                "started_at": "2026-08-05T00:00:00Z",
                "log_path": str(repo / "log.txt"),
            }
        ),
        encoding="utf-8",
    )

    (repo / "orchestrator.config.yaml").write_text(
        "devin:\n  sessions_dir: custom-sessions\n",
        encoding="utf-8",
    )

    registry_data = {
        "version": 1,
        "repos": {
            "owner/repo": {
                "repo_root": str(repo),
                "name_with_owner": "owner/repo",
                "config_path": str(repo / "orchestrator.config.yaml"),
                "state_dir": str(state),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
        },
    }
    fleet_json.write_text(json.dumps(registry_data), encoding="utf-8")
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 1
    assert skipped_repos == []


def test_count_fleet_live_sessions_respects_global_devin_sessions_dir_override(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)
    fleet_json = fleet_dir / "fleet.json"

    (fleet_dir / "config.yaml").write_text(
        "devin:\n  sessions_dir: custom-sessions\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    state = repo / ".var" / "charlie-work"
    state.mkdir(parents=True)

    custom_sessions = repo / "custom-sessions"
    custom_sessions.mkdir(parents=True)
    (custom_sessions / "issue-1.json").write_text(
        json.dumps(
            {
                "issue_number": 1,
                "branch": "main",
                "worktree_path": str(repo / "worktrees" / "issue-1"),
                "prompt_path": str(repo / "prompt.md"),
                "command": ["devin"],
                "pid": 1234,
                "started_at": "2026-08-05T00:00:00Z",
                "log_path": str(repo / "log.txt"),
            }
        ),
        encoding="utf-8",
    )

    registry_data = {
        "version": 1,
        "repos": {
            "owner/repo": {
                "repo_root": str(repo),
                "name_with_owner": "owner/repo",
                "config_path": str(repo / "orchestrator.config.yaml"),
                "state_dir": str(state),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
        },
    }
    fleet_json.write_text(json.dumps(registry_data), encoding="utf-8")
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: True)

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 1
    assert skipped_repos == []


def test_count_fleet_live_sessions_skips_repo_with_null_state_dir(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)
    fleet_json = fleet_dir / "fleet.json"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    monkeypatch.chdir(tmp_path)

    registry_data = {
        "version": 1,
        "repos": {
            "owner/repo": {
                "repo_root": str(repo),
                "name_with_owner": "owner/repo",
                "config_path": str(repo / "orchestrator.config.yaml"),
                "state_dir": None,
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
        },
    }
    fleet_json.write_text(json.dumps(registry_data), encoding="utf-8")
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 0
    assert "owner/repo" in skipped_repos
    assert len(skipped_repos) == 1


def test_count_fleet_live_sessions_skips_repo_with_malformed_config(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)
    fleet_json = fleet_dir / "fleet.json"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()

    state = repo / ".var" / "charlie-work"
    state.mkdir(parents=True)

    (repo / "orchestrator.config.yaml").write_text(
        "devin:\n  sessions_dir: [unclosed\n",
        encoding="utf-8",
    )

    registry_data = {
        "version": 1,
        "repos": {
            "owner/repo": {
                "repo_root": str(repo),
                "name_with_owner": "owner/repo",
                "config_path": str(repo / "orchestrator.config.yaml"),
                "state_dir": str(state),
                "first_seen": "2024-01-01T00:00:00Z",
                "last_seen": "2024-01-01T00:00:00Z",
            },
        },
    }
    fleet_json.write_text(json.dumps(registry_data), encoding="utf-8")
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 0
    assert "owner/repo" in skipped_repos
    assert len(skipped_repos) == 1


def test_fleet_registry_touch_repo_first_call(tmp_path: Path) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    gh = FakeGitHub(repo_root=repo_root)

    registry = touch_repo(str(tmp_path / "fleet"), repo_root, paths, gh)

    assert "repos" in registry
    assert "owner/repo" in registry["repos"]
    entry = registry["repos"]["owner/repo"]
    assert entry["repo_root"] == str(repo_root)
    assert entry["name_with_owner"] == "owner/repo"
    assert entry["config_path"] == str(repo_root / "orchestrator.config.yaml")
    assert entry["state_dir"] == str(paths.root)
    assert entry["first_seen"] == entry["last_seen"]


def test_fleet_registry_touch_repo_second_call(tmp_path: Path) -> None:
    from charlie_work import fleet_registry
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    gh = FakeGitHub(repo_root=repo_root)

    registry = touch_repo(str(tmp_path / "fleet"), repo_root, paths, gh)
    first_first_seen = registry["repos"]["owner/repo"]["first_seen"]
    first_last_seen = registry["repos"]["owner/repo"]["last_seen"]

    with patch.object(fleet_registry, "datetime", shifted_datetime(2)):
        registry = touch_repo(str(tmp_path / "fleet"), repo_root, paths, gh)
    second_first_seen = registry["repos"]["owner/repo"]["first_seen"]
    second_last_seen = registry["repos"]["owner/repo"]["last_seen"]

    assert second_first_seen == first_first_seen
    assert second_last_seen != first_last_seen
    assert second_last_seen > first_last_seen


def test_fleet_registry_touch_repo_moved_repo(tmp_path: Path) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    repo_root_old = tmp_path / "repo_old"
    repo_root_old.mkdir(parents=True, exist_ok=True)
    paths_old = runtime_paths(repo_root_old, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    gh_old = FakeGitHub(repo_root=repo_root_old)

    registry = touch_repo(str(tmp_path / "fleet"), repo_root_old, paths_old, gh_old)
    first_first_seen = registry["repos"]["owner/repo"]["first_seen"]

    repo_root_new = tmp_path / "repo_new"
    repo_root_new.mkdir(parents=True, exist_ok=True)
    paths_new = runtime_paths(repo_root_new, ".var/charlie-work")
    gh_new = FakeGitHub(repo_root=repo_root_new)

    registry = touch_repo(str(tmp_path / "fleet"), repo_root_new, paths_new, gh_new)

    entry = registry["repos"]["owner/repo"]
    assert entry["repo_root"] == str(repo_root_new)
    assert entry["first_seen"] == first_first_seen


def test_fleet_registry_touch_repo_gh_error(tmp_path: Path) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub, GitHubError

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            raise GitHubError("gh not available")

    gh = FakeGitHub(repo_root=repo_root)

    registry = touch_repo(str(tmp_path / "fleet"), repo_root, paths, gh)
    assert registry == {"version": 1, "repos": {}}


def test_fleet_registry_uses_state_lock(tmp_path: Path) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.github import GitHub

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    gh = FakeGitHub(repo_root=repo_root)

    from charlie_work.state import save_state

    original_save_state = save_state
    calls = []

    def spy_save_state(path: Path, data: dict) -> dict:
        calls.append(path)
        return original_save_state(path, data)

    with patch("charlie_work.fleet_registry.save_state", side_effect=spy_save_state):
        touch_repo(str(tmp_path / "fleet"), repo_root, paths, gh)

    assert len(calls) == 1
    assert calls[0] == tmp_path / "fleet" / "fleet.json"


@patch("charlie_work.fleet_registry._load_registry")
@patch("charlie_work.fleet_registry.GitHub")
def test_count_fleet_runners_skips_local_issues_repo_quietly(
    mock_gh_class: MagicMock,
    mock_load_registry: MagicMock,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Issue #1702: a registered repo whose config enables the local-file
    issue source has no GitHub remote, so it has no self-hosted runners to
    count. It must contribute (0, 0) without constructing a GitHub client,
    without a warning, and without a skipped_repos entry — a permanent skip
    entry for a healthy repo trains the operator to ignore the list."""
    from charlie_work.fleet_registry import count_fleet_runners
    from charlie_work.github import GitHubError

    gh_repo = tmp_path / "repo1"
    gh_repo.mkdir()
    (gh_repo / ".git").mkdir()

    local_repo = tmp_path / "localrepo"
    local_repo.mkdir()
    (local_repo / ".git").mkdir()
    (local_repo / "orchestrator.config.yaml").write_text(
        "local_issues:\n  enabled: true\n", encoding="utf-8"
    )

    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": str(gh_repo),
                "config_path": str(gh_repo / "orchestrator.config.yaml"),
            },
            "local/localrepo": {
                "repo_root": str(local_repo),
                "config_path": str(local_repo / "orchestrator.config.yaml"),
            },
            "owner/missing": {
                "repo_root": str(tmp_path / "missing"),
                "config_path": str(tmp_path / "missing" / "orchestrator.config.yaml"),
            },
        }
    }
    mock_load_registry.return_value = registry

    gh_client = MagicMock()
    gh_client.self_hosted_runners.return_value = {"runners": [{"busy": False}, {"busy": True}]}
    local_client = MagicMock()
    local_client.self_hosted_runners.side_effect = GitHubError("no GitHub remote")
    mock_gh_class.side_effect = [gh_client, local_client]

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_registry"):
        total, busy, skipped = count_fleet_runners(str(tmp_path / "fleet"))

    assert total == 2
    assert busy == 1
    assert skipped == ["owner/missing"]
    mock_gh_class.assert_called_once_with(repo_root=gh_repo, runtime=None)
    local_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "local/localrepo" in record.getMessage()
    ]
    assert local_warnings == []


@patch("charlie_work.fleet_registry._load_registry")
@patch("charlie_work.fleet_registry.GitHub")
def test_count_fleet_runners_local_issues_enabled_via_fleet_layer(
    mock_gh_class: MagicMock,
    mock_load_registry: MagicMock,
    tmp_path: Path,
) -> None:
    """Issue #1702: the discriminator is the repo's *layered* config, not a
    bare per-repo load. When ``local_issues.enabled`` lives only in the
    fleet-wide global layer (<fleet_dir>/config.yaml) and the repo has no
    per-repo config at all, the repo must still be recognised as local — a
    bare load_config on the repo path would read it as "disabled".
    """
    from charlie_work.fleet_registry import count_fleet_runners

    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    (fleet_dir / "config.yaml").write_text("local_issues:\n  enabled: true\n", encoding="utf-8")

    local_repo = tmp_path / "localrepo"
    local_repo.mkdir()
    (local_repo / ".git").mkdir()

    registry = {
        "repos": {
            "local/localrepo": {
                "repo_root": str(local_repo),
                "config_path": str(local_repo / "orchestrator.config.yaml"),
            }
        }
    }
    mock_load_registry.return_value = registry

    total, busy, skipped = count_fleet_runners(str(fleet_dir))

    assert (total, busy, skipped) == (0, 0, [])
    mock_gh_class.assert_not_called()


@patch("charlie_work.registered_repos.load_layered_config")
@patch("charlie_work.fleet_registry._load_registry")
@patch("charlie_work.fleet_registry.GitHub")
def test_count_fleet_runners_config_load_failure_falls_back_to_github(
    mock_gh_class: MagicMock,
    mock_load_registry: MagicMock,
    mock_load_config: MagicMock,
    tmp_path: Path,
) -> None:
    """Issue #1702: when the repo's layered config fails to load,
    count_fleet_runners must not raise and must not silently skip the repo.
    An unreadable config cannot prove the repo is local, so the function
    falls through to the GitHub path, whose own failure handling lands the
    repo in skipped_repos — the honest outcome for a repo that could not be
    classified. Asserts the layered-config probe ran (which is also what
    discriminates this from the pre-#1702 code, which never consulted repo
    config at all), the GitHub client was still constructed for the repo,
    and a failed runner query lands it in skipped_repos.
    """
    from charlie_work.config import ConfigError
    from charlie_work.fleet_registry import count_fleet_runners
    from charlie_work.github import GitHubError

    repo = tmp_path / "repo1"
    repo.mkdir()
    (repo / ".git").mkdir()

    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": str(repo),
                "config_path": str(repo / "orchestrator.config.yaml"),
            }
        }
    }
    mock_load_registry.return_value = registry
    mock_load_config.side_effect = ConfigError("unreadable config")

    gh_client = MagicMock()
    gh_client.self_hosted_runners.side_effect = GitHubError("gh api failed")
    mock_gh_class.return_value = gh_client

    total, busy, skipped = count_fleet_runners(str(tmp_path / "fleet"))

    mock_load_config.assert_called_once()
    mock_gh_class.assert_called_once_with(repo_root=repo, runtime=None)
    assert (total, busy, skipped) == (0, 0, ["owner/repo1"])
