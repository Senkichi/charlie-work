from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _heartbeat_check_fixtures import _load_heartbeat_check
from test_fleet_dir_flag_registry import _run
from charlie_work import fleet_registry
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.fleet_registry import _load_registry, touch_repo
from charlie_work.github import GitHub
from charlie_work.paths import runtime_paths


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


@pytest.mark.parametrize("repos_value", [[], None, "x", 7])
def test_load_registry_treats_non_mapping_repos_as_empty(
    tmp_path: Path, repos_value: object, caplog: pytest.LogCaptureFixture
) -> None:
    _write_fleet(tmp_path, repos_value)

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_registry"):
        registry = _load_registry(tmp_path / "fleet.json")

    assert registry["repos"] == {}
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(type(repos_value).__name__ in message for message in warnings), warnings


@pytest.mark.parametrize("fleet_command", ["status", "review-queue", "operator-queue"])
@pytest.mark.parametrize("repos_value", [[], None, "x"])
def test_read_only_command_survives_non_mapping_repos(
    tmp_path: Path, fleet_command: str, repos_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    _write_fleet(fleet_dir, repos_value)

    result = _run(fleet_command, str(fleet_dir))

    assert result.data["repos"] == {}


def test_fleet_loop_survives_non_mapping_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    _write_fleet(fleet_dir, [])

    result = fleet_loop(fleet_dir_override=str(fleet_dir), global_config=None, work_only=False)

    assert result.data["repos"] == {}


def test_touch_repo_rewrites_non_mapping_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # touch_repo refuses repo roots under the system temp dir (issue 1372);
    # point that guard somewhere else so the tmp_path repo can register.
    monkeypatch.setattr(fleet_registry, "_get_temp_dir", lambda: str(tmp_path / "not-temp"))
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, [])
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    paths = runtime_paths(repo_root, ".var/charlie-work")
    touch_repo(str(fleet_dir), repo_root, paths, FakeGitHub(repo_root=repo_root))

    data = json.loads((fleet_dir / "fleet.json").read_text(encoding="utf-8"))
    assert list(data["repos"]) == ["owner/repo"]


@pytest.mark.parametrize("repos_value", [[], None, "x", 7])
def test_heartbeat_load_repos_reports_non_mapping_repos_as_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repos_value: object
) -> None:
    hb = _load_heartbeat_check()
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, repos_value)
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    repos, error = hb.load_repos()

    assert repos == []
    assert error is not None
    assert type(repos_value).__name__ in error
