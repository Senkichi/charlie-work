from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from _fleet_registry_fixtures import _run
from charlie_work import cli

_REGISTRY_READERS = frozenset({"status", "review-queue", "operator-queue"})


def _fleet_subcommand_choices() -> list[str]:
    parser = cli.build_parser()
    top_sub = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    fleet_parser = top_sub.choices["fleet"]
    fleet_sub = next(
        action
        for action in fleet_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return sorted(fleet_sub.choices)


def _registry_entry(repo_root: Path) -> dict[str, str]:
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return {
        "repo_root": str(repo_root),
        "name_with_owner": "owner/x",
        "config_path": str(repo_root / "orchestrator.config.yaml"),
        "state_dir": str(repo_root / ".var" / "charlie-work"),
        "first_seen": now,
        "last_seen": now,
    }


def _write_registry(fleet_dir: Path, repo_key: str, repo_root: Path) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo_root.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": {repo_key: _registry_entry(repo_root)}}),
        encoding="utf-8",
    )


@pytest.fixture()
def decoy_and_override(tmp_path: Path) -> tuple[Path, Path]:
    decoy = tmp_path / "fleet"
    override = tmp_path / "override-fleet"
    _write_registry(decoy, "owner/repo-a", tmp_path / "repo-a")
    _write_registry(override, "owner/repo-b", tmp_path / "repo-b")
    return decoy, override


@pytest.mark.parametrize(
    "fleet_command",
    sorted(_REGISTRY_READERS),
    ids=sorted(_REGISTRY_READERS),
)
def test_fleet_dir_flag_reaches_registry(decoy_and_override, fleet_command: str) -> None:
    choices = _fleet_subcommand_choices()
    assert fleet_command in choices, (
        f"argparse fleet subparser lost the '{fleet_command}' choice; "
        "this test's parametrization is no longer covering it"
    )
    _decoy, override = decoy_and_override

    result = _run(fleet_command, str(override))

    assert result.ok is True, result.data
    assert "owner/repo-b" in result.data["repos"]
    assert "owner/repo-a" not in result.data["repos"]
    assert result.data.get("stale", []) == []


@pytest.mark.parametrize(
    "fleet_command",
    sorted(_REGISTRY_READERS),
    ids=sorted(_REGISTRY_READERS),
)
def test_no_flag_reads_decoy_registry(decoy_and_override, fleet_command: str) -> None:
    assert fleet_command in _fleet_subcommand_choices()
    decoy, _override = decoy_and_override

    result = _run(fleet_command, None)

    assert result.ok is True, result.data
    assert "owner/repo-a" in result.data["repos"]
    assert "owner/repo-b" not in result.data["repos"]
    assert result.data.get("stale", []) == []


def test_parametrization_covers_every_argparse_fleet_choice() -> None:
    non_registry = set(_fleet_subcommand_choices()) - _REGISTRY_READERS
    ACCOUNTED = {
        "work",
        "bash-rats",
        "supervise",
        "supervise-loop",
        "stop",
        "pause",
        "resume",
        "retire",
        "unretire",
    }
    assert non_registry <= ACCOUNTED, (
        f"new fleet subcommand(s) {sorted(non_registry - ACCOUNTED)} were added to "
        "the argparse fleet subparser but are accounted nowhere: if they read "
        "the fleet registry, add them to _REGISTRY_READERS and cover them; "
        "otherwise add them to ACCOUNTED with a citation."
    )
