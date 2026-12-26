"""A relative config_path in fleet.json means repo_root/<path> for every in-package reader.

Retirement already anchors it there; the live-count walker, the deprecated-key
retirement sweep and the CI env strip must read the same file.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from charlie_work.ci_fleet_env_strip import _load_repo_config
from charlie_work.config_retirement_sweep import _enumerate_layer_slots
from charlie_work.fleet_registry import _iter_registered_repo_contexts, read_fleet_registry
from charlie_work.repo_retirement import entry_is_retired


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _retired_repo(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "orchestrator.config.yaml").write_text("fleet:\n  retired: true\n", encoding="utf-8")
    state = repo / ".var" / "charlie-work"
    state.mkdir(parents=True)
    entry = {
        "repo_root": str(repo),
        "config_path": "orchestrator.config.yaml",
        "state_dir": str(state),
        "last_seen": _now(),
    }
    return repo, entry


def _write_fleet(tmp_path: Path, repos: dict[str, Any]) -> Path:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )
    return fleet_dir


def _chdir_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)


def test_live_count_walker_and_entry_is_retired_agree_on_relative_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, entry = _retired_repo(tmp_path)
    fleet_dir = _write_fleet(tmp_path, {"owner/retired": entry})
    _chdir_elsewhere(tmp_path, monkeypatch)

    assert entry_is_retired(entry) is True
    yielded = list(_iter_registered_repo_contexts(str(fleet_dir), []))
    assert [key for key, *_ in yielded] == []


def test_retirement_sweep_enumerates_the_anchored_repo_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, entry = _retired_repo(tmp_path)
    (repo / "orchestrator.config.yaml").write_text("fleet:\n  retired: false\n", encoding="utf-8")
    fleet_dir = _write_fleet(tmp_path, {"owner/r": entry})
    _chdir_elsewhere(tmp_path, monkeypatch)

    def run_git(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(ok=False)

    slots, blocked = _enumerate_layer_slots(
        read_fleet_registry(str(fleet_dir)).select(),
        fleet_dir_override=str(fleet_dir),
        run_git=run_git,
    )

    assert blocked == []
    assert [slot.path for slot in slots if slot.repo == "owner/r"] == [
        repo / "orchestrator.config.yaml"
    ]


def test_env_strip_loads_the_anchored_repo_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, entry = _retired_repo(tmp_path)
    fleet_dir = _write_fleet(tmp_path, {"owner/r": entry})
    _chdir_elsewhere(tmp_path, monkeypatch)

    config = _load_repo_config(read_fleet_registry(str(fleet_dir)).get("owner/r"))

    assert config.fleet.retired is True


def test_entry_config_path_anchors_relative_path_at_repo_root(tmp_path: Path) -> None:
    from charlie_work.repo_retirement import entry_config_path

    repo = tmp_path / "repo"
    absolute = tmp_path / "elsewhere" / "custom.yaml"

    assert entry_config_path(repo, {"config_path": "orchestrator.config.yaml"}) == (
        repo / "orchestrator.config.yaml"
    )
    assert entry_config_path(repo, {"config_path": "sub/custom.yaml"}) == (
        repo / "sub" / "custom.yaml"
    )
    assert entry_config_path(repo, {"config_path": str(absolute)}) == absolute
    assert entry_config_path(repo, {"config_path": None}) is None
    assert entry_config_path(repo, {"config_path": ""}) is None
    assert entry_config_path(repo, {}) is None
