from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from _fleet_registry_fixtures import _run


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


@pytest.mark.parametrize("fleet_command", ["review-queue", "operator-queue"])
@pytest.mark.parametrize("root_value", [None, "", "__absent__"])
def test_queue_command_isolates_rootless_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fleet_command: str, root_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    good = tmp_path / "good"
    good.mkdir()
    # Run from a directory that exists, so a cwd fallback would be visible
    # as an aggregated "owner/bad" row instead of an error.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    bad_entry: dict[str, object] = {"name_with_owner": "owner/bad", "last_seen": _now()}
    if root_value != "__absent__":
        bad_entry["repo_root"] = root_value
    _write_fleet(
        fleet_dir,
        {
            "owner/good": {"repo_root": str(good), "last_seen": _now()},
            "owner/bad": bad_entry,
        },
    )

    result = _run(fleet_command, str(fleet_dir))

    assert "owner/good" in result.data["repos"]
    assert "owner/bad" not in result.data["repos"]
    assert [e["repo_key"] for e in result.data["errors"]] == ["owner/bad"]
    assert result.ok is False
