"""The config-only fleet_dispatch walkers read through the typed Fleet registry."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from charlie_work import fleet_dispatch
from charlie_work.fleet_registry import FleetRegistry, parse_registry


def test_typed_registry_reads_through_load_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        fleet_dispatch,
        "_load_registry",
        lambda _path: {
            "repos": {
                "o/good": {"repo_root": "repo", "state_dir": "state"},
                "o/bad": "x",
            }
        },
    )

    registry = fleet_dispatch._typed_registry(None)

    assert [repo.key for repo in registry.repos] == ["o/good"]
    assert registry.malformed_keys == ("o/bad",)


def _parse_repo_registry(tmp_path: Path, name: str, *, retired: bool) -> FleetRegistry:
    repo = tmp_path / name
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    config_path = repo / "orchestrator.config.yaml"
    config_path.write_text(
        f"fleet:\n  retired: {'true' if retired else 'false'}\n",
        encoding="utf-8",
    )
    last_seen = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    data = {
        "repos": {
            "o/r": {
                "repo_root": str(repo),
                "config_path": str(config_path),
                "state_dir": str(state_dir),
                "last_seen": last_seen,
            }
        }
    }
    return parse_registry(
        json.dumps(data),
        path=tmp_path / "fleet.json",
        fleet_dir_override=None,
    )


def test_fleet_has_configured_repos_uses_the_typed_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for retired, expected in ((True, False), (False, True)):
        registry = _parse_repo_registry(tmp_path, f"repo-{retired}", retired=retired)
        monkeypatch.setattr(
            fleet_dispatch,
            "_typed_registry",
            lambda _override, registry=registry: registry,
        )

        assert (
            fleet_dispatch._fleet_has_configured_repos(str(tmp_path / "missing"), None) is expected
        )


def test_take_fleet_snapshot_uses_the_typed_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _parse_repo_registry(tmp_path, "repo", retired=False)
    monkeypatch.setattr(fleet_dispatch, "_typed_registry", lambda _override: registry)

    snapshot = fleet_dispatch._take_fleet_snapshot(fleet_dir_override=str(tmp_path / "missing"))

    assert {key for key, _snap in snapshot.repo_snapshots} == {"o/r"}
