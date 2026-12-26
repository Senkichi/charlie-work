from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from _cli_fixtures import (
    _FakeGitHub,
    _make_repo,
)
from charlie_work import cli


def test_cli_dry_run_does_not_write_fleet_registry_through_build_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)
    summary = repo / "summary.md"
    summary.write_text("lgtm", encoding="utf-8")

    fleet_json = Path(tmp_path / "fleet" / "fleet.json")

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "--dry-run",
            "verdict",
            "--pr",
            "1",
            "--decision",
            "approved",
            "--summary-file",
            str(summary),
        ]
    )

    assert rc == 0
    assert not fleet_json.exists(), (
        "fleet.json must not be created in dry-run mode (build_app/touch_repo "
        "dropped the dry_run= kwarg)"
    )


def test_cli_dry_run_does_not_write_fleet_registry_through_doctor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)

    monkeypatch.setattr(cli, "run_doctor", lambda *a, **k: (True, []))

    fleet_json = Path(tmp_path / "fleet" / "fleet.json")

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "--dry-run",
            "doctor",
        ]
    )

    assert rc == 0
    assert not fleet_json.exists(), (
        "fleet.json must not be created in dry-run mode (doctor/touch_repo "
        "dropped the dry_run= kwarg)"
    )


def _iter_subparsers(parser: Any, prefix: tuple[str, ...] = ()) -> Any:
    import argparse

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield (*prefix, name), sub
                yield from _iter_subparsers(sub, (*prefix, name))


def _dry_run_action(parser: Any) -> Any:
    for action in parser._actions:
        if "--dry-run" in getattr(action, "option_strings", ()):
            return action
    return None


def test_every_subcommand_dry_run_flag_defers_to_the_global_one() -> None:
    import argparse

    parser = cli.build_parser()
    offenders = []
    for path, sub in _iter_subparsers(parser):
        action = _dry_run_action(sub)
        if action is not None and action.default is not argparse.SUPPRESS:
            offenders.append(" ".join(path))
        elif "dry_run" in sub._defaults:
            offenders.append(" ".join(path) + " (via set_defaults)")

    assert offenders == [], (
        "these subcommands clobber the global --dry-run; route them through "
        f"cli._add_dry_run: {offenders}"
    )

    assert _dry_run_action(parser).default is False


def test_set_defaults_clobbers_a_global_flag_too() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    leaf = parser.add_subparsers(dest="command").add_parser("leaf")
    leaf.set_defaults(dry_run=False)

    assert _dry_run_action(leaf) is None, "no action to inspect -- that is the point"
    assert parser.parse_args(["--dry-run", "leaf"]).dry_run is False


def test_global_dry_run_reaches_runners_allocate_in_either_position() -> None:
    parser = cli.build_parser()

    assert parser.parse_args(["--dry-run", "runners", "allocate"]).dry_run is True
    assert parser.parse_args(["runners", "allocate", "--dry-run"]).dry_run is True
    assert parser.parse_args(["runners", "allocate"]).dry_run is False


def test_global_dry_run_reaches_scheme_in_either_position() -> None:
    parser = cli.build_parser()

    assert parser.parse_args(["--dry-run", "scheme"]).dry_run is True
    assert parser.parse_args(["scheme", "--dry-run"]).dry_run is True
    assert parser.parse_args(["scheme"]).dry_run is False
