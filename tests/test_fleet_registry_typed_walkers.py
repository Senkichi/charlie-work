"""Typed fleet-registry reads for the live-count walker (issue #3479)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from charlie_work import fleet_registry
from charlie_work.fleet_registry import _iter_registered_repo_contexts


def test_live_count_walker_reads_through_read_fleet_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = repo / "orchestrator.config.yaml"
    config_path.write_text("", encoding="utf-8")
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    key = "owner/repo"
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    fleet_json_path = fleet_dir / "fleet.json"
    registry = fleet_registry.parse_registry(
        json.dumps(
            {
                "version": 1,
                "repos": {
                    key: {
                        "repo_root": str(repo),
                        "config_path": str(config_path),
                        "state_dir": str(state_dir),
                        "last_seen": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    }
                },
            }
        ),
        path=fleet_json_path,
        fleet_dir_override=str(fleet_dir),
    )
    monkeypatch.setattr(
        fleet_registry,
        "read_fleet_registry",
        lambda _fleet_dir_override: registry,
    )

    skipped: list[str] = []
    contexts = list(_iter_registered_repo_contexts(str(fleet_dir), skipped))

    assert [context[0] for context in contexts] == [key]
    assert skipped == []
