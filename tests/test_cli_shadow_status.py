from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from _src_ast import parsed

from charlie_work import cli
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import log_event
from charlie_work.paths import runtime_paths
from charlie_work.command_result import CommandResult


def _shadow_status_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Path, Path, argparse.Namespace]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    fleet_directory = tmp_path / "fleet"
    monkeypatch.setattr(cli, "find_repo_root", lambda repo, explicit=False, **kw: repo_root)
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_directory), "runners", "shadow-status"]
    )
    return repo_root, fleet_directory, args


def _allocation_state_file(repo_root: Path) -> Path:
    paths = runtime_paths(repo_root, OrchestratorConfig().runtime.state_dir)
    return paths.state_file


def _write_allocation_event(state_file: Path, *, source: str, actuating_planner: str) -> None:
    log_event(
        state_file,
        "runner_allocation",
        {
            "source": source,
            "actuating_planner": actuating_planner,
            "budget": 8,
            "budget_reason": "test",
            "changes": [],
            "applied": [],
            "dry_run": False,
            "notes": [],
            "targets": [],
        },
    )


def _journal_record(
    pass_id: str,
    *,
    agreed: bool,
    changes: list[Any] | None = None,
    shadow_changes: list[Any] | None = None,
) -> dict[str, Any]:
    live_changes = changes or []
    shadow = shadow_changes if shadow_changes is not None else list(live_changes)
    return {
        "pass_id": pass_id,
        "inputs": {},
        "live_plan": {
            "budget": 1,
            "budget_reason": "test",
            "targets": [],
            "changes": live_changes,
            "notes": [],
        },
        "shadow_plan": {
            "budget": 1,
            "budget_reason": "test",
            "targets": [],
            "changes": shadow,
            "notes": [],
        },
        "agreed": agreed,
        "outcome": "ok",
        "differences": [],
        "shadow_ms": 1.0,
    }


def _write_journal(fleet_directory: Path, records: list[dict[str, Any]]) -> Path:
    fleet_directory.mkdir(parents=True, exist_ok=True)
    journal_file = fleet_directory / "shadow-planner-diff.jsonl"
    with journal_file.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")
    return journal_file


def test_run_runners_shadow_status_reports_not_found_for_missing_stores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)

    result = cli.run_runners_shadow_status(args)

    assert result.ok is True
    assert result.data["events_db"]["found"] is False
    assert result.data["journal"]["found"] is False
    assert result.data["actuating"] is None
    assert result.data["configured_not_yet_in_effect"] is None
    assert result.data["agreement_streak"] is None
    assert result.data["change_agreement_streak"] is None
    assert result.data["gate"] is None
    assert not _allocation_state_file(repo_root).parent.joinpath("events.db").exists(), (
        "looking for events.db must not create it"
    )
    assert not fleet_directory.exists(), "looking for the journal must not create the fleet dir"


def test_run_runners_shadow_status_actuating_from_latest_prologue_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root, _fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    state_file = _allocation_state_file(repo_root)
    _write_allocation_event(state_file, source="prologue", actuating_planner="legacy")
    _write_allocation_event(state_file, source="prologue", actuating_planner="new")

    result = cli.run_runners_shadow_status(args)

    assert result.data["events_db"]["found"] is True
    assert result.data["actuating"]["planner"] == "new"
    assert result.data["configured_not_yet_in_effect"] is None


def test_run_runners_shadow_status_newer_cli_row_is_pending_not_actuating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root, _fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    state_file = _allocation_state_file(repo_root)
    _write_allocation_event(state_file, source="prologue", actuating_planner="legacy")
    _write_allocation_event(state_file, source="cli", actuating_planner="new")

    result = cli.run_runners_shadow_status(args)

    assert result.data["actuating"]["planner"] == "legacy", (
        "the supervisor has not respawned yet -- actuating must not jump to the cli row's planner"
    )
    assert result.data["configured_not_yet_in_effect"] is not None
    assert result.data["configured_not_yet_in_effect"]["planner"] == "new"
    assert (
        result.data["actuating"]["planner"]
        != result.data["configured_not_yet_in_effect"]["planner"]
    ), "the two fields must disagree here -- that disagreement is the whole point of trap 2"


def test_run_runners_shadow_status_older_cli_row_is_not_surfaced_as_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root, _fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    state_file = _allocation_state_file(repo_root)
    _write_allocation_event(state_file, source="cli", actuating_planner="new")
    _write_allocation_event(state_file, source="prologue", actuating_planner="new")

    result = cli.run_runners_shadow_status(args)

    assert result.data["actuating"]["planner"] == "new"
    assert result.data["configured_not_yet_in_effect"] is None


def test_run_runners_shadow_status_change_streak_excludes_noop_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    real_change = [{"repo": "x/y", "runner": "r-1", "action": "start", "reason": "test"}]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=True, changes=[]),
            _journal_record("p2", agreed=True, changes=[]),
            _journal_record("p3", agreed=True, changes=[]),
            _journal_record("p4", agreed=True, changes=real_change),
            _journal_record("p5", agreed=True, changes=[]),
        ],
    )

    result = cli.run_runners_shadow_status(args)

    assert result.data["journal"]["found"] is True
    assert result.data["agreement_streak"] == {"streak": 5, "total": 5}
    assert result.data["change_agreement_streak"] == {"streak": 1, "total": 1}, (
        "must count only the one changed pass, not be inflated by the 4 surrounding no-op passes"
    )


def test_run_runners_shadow_status_streaks_break_on_disagreement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    change = [{"repo": "x/y", "runner": "r-1", "action": "start", "reason": "test"}]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=True, changes=change),
            _journal_record("p2", agreed=False, changes=change),
            _journal_record("p3", agreed=True, changes=change),
        ],
    )

    result = cli.run_runners_shadow_status(args)

    assert result.data["agreement_streak"] == {"streak": 1, "total": 3}
    assert result.data["change_agreement_streak"] == {"streak": 1, "total": 3}


def test_run_runners_shadow_status_gate_uses_real_ci_fleet_evaluate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ci_fleet.shadow_gate import REQUIRED_STREAK

    _repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    _write_journal(
        fleet_directory,
        [_journal_record(f"p{i}", agreed=True, changes=[]) for i in range(3)],
    )

    result = cli.run_runners_shadow_status(args)

    gate = result.data["gate"]
    assert gate is not None
    assert gate["streak"] == 3
    assert gate["streak_required"] == REQUIRED_STREAK
    assert REQUIRED_STREAK > 3, "sanity: the fixture must be short of the real threshold"
    assert gate["streak_ok"] is False
    assert gate["ok"] is False, "3/200 must not open the gate"
    assert "GATE CLOSED" in gate["report"]


def test_shadow_status_subcommand_is_registered() -> None:
    args = cli.build_parser().parse_args(["runners", "shadow-status"])
    assert args.command == "runners"
    assert args.runners_command == "shadow-status"


def test_main_dispatches_runners_shadow_status(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_result = CommandResult(ok=True, message="runners shadow-status complete", data={})
    mock = MagicMock(return_value=mock_result)
    monkeypatch.setattr(cli, "run_runners_shadow_status", mock)

    exit_code = cli.main(["runners", "shadow-status"])

    assert exit_code == 0
    mock.assert_called_once()


def test_main_runners_shadow_status_renders_pending_planner_and_note_ordering(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    state_file = _allocation_state_file(repo_root)
    _write_allocation_event(state_file, source="prologue", actuating_planner="legacy")
    _write_allocation_event(state_file, source="cli", actuating_planner="new")
    real_change = [{"repo": "x/y", "runner": "r-1", "action": "start", "reason": "test"}]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=True, changes=[]),
            _journal_record("p2", agreed=True, changes=real_change),
        ],
    )

    exit_code = cli.main(["--fleet-dir", str(fleet_directory), "runners", "shadow-status"])

    assert exit_code == 0
    out = capsys.readouterr().out
    actuating_lines = [line for line in out.splitlines() if line.strip().startswith("Actuating")]
    assert len(actuating_lines) == 1, out
    assert "legacy" in actuating_lines[0]
    assert "new" not in actuating_lines[0]
    pending_lines = [line for line in out.splitlines() if "NOT YET IN EFFECT" in line]
    assert len(pending_lines) == 1, out
    assert "new" in pending_lines[0]
    assert "legacy" not in pending_lines[0]
    gate_idx = out.index("Gate ok=")
    note_idx = out.index("Note: criterion 1a")
    assert note_idx > gate_idx, (
        "the qualifier note must print after the gate report, not before it -- "
        "otherwise 'GATE OPEN' is the last word an operator reads, exactly the "
        "advisor-flagged regression this test pins"
    )
    assert "compared 1 time(s)" in out


def test_run_runners_shadow_status_by_action_counts_individual_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    park = [{"repo": "x/y", "runner": "r-1", "action": "park", "reason": "test"}]
    starts = [
        {"repo": "x/y", "runner": "r-1", "action": "start", "reason": "test"},
        {"repo": "x/z", "runner": "r-2", "action": "start", "reason": "test"},
    ]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=True, changes=park),
            _journal_record("p2", agreed=True, changes=park),
            _journal_record("p3", agreed=True, changes=park),
            _journal_record("p4", agreed=True, changes=starts),
            _journal_record("p5", agreed=True, changes=starts),
        ],
    )

    result = cli.run_runners_shadow_status(args)

    assert result.data["change_agreement_streak"] == {"streak": 5, "total": 5}
    by_action = result.data["change_agreement_streak_by_action"]
    assert by_action["park"] == {"streak": 3, "total": 3}
    assert by_action["start"] == {"streak": 4, "total": 4}


def test_run_runners_shadow_status_by_action_trailing_streak_per_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    park = [{"repo": "x/y", "runner": "r-1", "action": "park", "reason": "test"}]
    start = [{"repo": "x/y", "runner": "r-1", "action": "start", "reason": "test"}]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=True, changes=park),
            _journal_record("p2", agreed=True, changes=start),
            _journal_record("p3", agreed=False, changes=start),
            _journal_record("p4", agreed=True, changes=park),
            _journal_record("p5", agreed=True, changes=park),
        ],
    )

    result = cli.run_runners_shadow_status(args)

    by_action = result.data["change_agreement_streak_by_action"]
    assert by_action["park"] == {"streak": 2, "total": 3}
    assert by_action["start"] == {"streak": 0, "total": 2}


def test_run_runners_shadow_status_by_action_skips_disputed_action_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    live_start = [{"repo": "x/y", "runner": "r-1", "action": "start", "reason": "test"}]
    shadow_park = [{"repo": "x/y", "runner": "r-1", "action": "park", "reason": "test"}]
    park = [{"repo": "x/y", "runner": "r-1", "action": "park", "reason": "test"}]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=False, changes=live_start, shadow_changes=shadow_park),
            _journal_record("p2", agreed=True, changes=park),
        ],
    )

    result = cli.run_runners_shadow_status(args)

    assert result.data["change_agreement_streak"] == {"streak": 1, "total": 2}
    by_action = result.data["change_agreement_streak_by_action"]
    assert by_action["start"] == {"streak": 0, "total": 0}
    assert by_action["park"] == {"streak": 1, "total": 1}


def test_main_runners_shadow_status_renders_action_split_and_zero_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root, fleet_directory, args = _shadow_status_setup(monkeypatch, tmp_path)
    state_file = _allocation_state_file(repo_root)
    _write_allocation_event(state_file, source="prologue", actuating_planner="new")
    park = [{"repo": "x/y", "runner": "r-1", "action": "park", "reason": "test"}]
    _write_journal(
        fleet_directory,
        [
            _journal_record("p1", agreed=True, changes=[]),
            _journal_record("p2", agreed=True, changes=park),
        ],
    )

    exit_code = cli.main(["--fleet-dir", str(fleet_directory), "runners", "shadow-status"])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "Agreement streak (passes with a real change)" in out
    assert "park:" in out
    assert "start:" in out
    assert "0/0" in out
    assert "provisioning path" in out


def test_runners_shadow_status_command_does_not_import_cli_at_module_level() -> None:
    import charlie_work

    module_path = Path(charlie_work.__path__[0]) / "runners_shadow_status_command.py"
    assert module_path.is_file(), f"expected {module_path} to exist"

    def cli_imports(node: ast.AST) -> list[str]:
        names: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return names
        if isinstance(node, ast.Import):
            names.extend(
                a.name
                for a in node.names
                if a.name == "charlie_work.cli" or a.name.startswith("charlie_work.cli.")
            )
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module == "charlie_work.cli" or (
                    node.module and node.module.startswith("charlie_work.cli.")
                ):
                    names.append(node.module)
                elif node.module == "charlie_work":
                    names.extend(f"charlie_work.{a.name}" for a in node.names if a.name == "cli")
            elif node.module == "cli":
                names.append(".cli")
        for child in ast.iter_child_nodes(node):
            names.extend(cli_imports(child))
        return names

    offenders = cli_imports(parsed(module_path))
    assert not offenders, (
        "runners_shadow_status_command.py imports charlie_work.cli at module "
        f"scope: {offenders}. cli imports this module to wire the parser, so a "
        "module-level import back is circular -- keep `from .cli import "
        "bootstrap_command` inside run_runners_shadow_status (issue #3248)."
    )
