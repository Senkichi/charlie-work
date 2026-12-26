"""Read-only fleet commands load the registry-recorded config path (issue #3477)."""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from charlie_work import cli, fleet_status
from charlie_work.command_result import CommandResult


def _arrange_recorded_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "orchestrator.config.yaml").write_text(
        "dispatch:\n  max_concurrent_sessions: 2\n", encoding="utf-8"
    )
    (repo / "custom.config.yaml").write_text(
        "dispatch:\n  max_concurrent_sessions: 7\n", encoding="utf-8"
    )
    state_dir = repo / "state"
    state_dir.mkdir()
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    (fleet_dir / "fleet.json").write_text(
        json.dumps(
            {
                "version": 1,
                "repos": {
                    "owner/repo": {
                        "repo_root": str(repo),
                        "config_path": "custom.config.yaml",
                        "state_dir": str(state_dir),
                        "last_seen": now,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    monkeypatch.chdir(sibling)
    return fleet_dir


def _run_readonly_command(fleet_command: str, fleet_dir: Path) -> tuple[CommandResult, MagicMock]:
    if fleet_command == "status":
        module: ModuleType = fleet_status
        runner = fleet_status.run_fleet_status
    elif fleet_command == "review-queue":
        module = cli
        runner = cli.run_fleet_review_queue
    else:
        module = cli
        runner = cli.run_fleet_operator_queue

    args = cli.build_parser().parse_args(["--fleet-dir", str(fleet_dir), "fleet", fleet_command])
    app_cls = MagicMock()
    app = app_cls.return_value
    app.status.return_value = MagicMock(ok=True, data={})
    app.review_queue.return_value = MagicMock(ok=True, data={})
    app.operator_queue.return_value = MagicMock(ok=True, data={})

    with ExitStack() as stack:
        stack.enter_context(patch.object(module, "runtime_paths", return_value=MagicMock()))
        stack.enter_context(patch.object(module, "github_client_for", return_value=MagicMock()))
        stack.enter_context(patch.object(module, "GitHub"))
        stack.enter_context(patch.object(module, "OrchestratorApp", app_cls))
        if fleet_command == "status":
            stack.enter_context(
                patch.object(module, "compute_api_worker_fleet_report", return_value=None)
            )
        result = runner(args)
    return result, app_cls


def _assert_recorded_config_and_fleet_dir(
    fleet_command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = _arrange_recorded_config(tmp_path, monkeypatch)

    result, app_cls = _run_readonly_command(fleet_command, fleet_dir)

    assert result.ok is True, result.data
    assert app_cls.call_args.args[2].dispatch.max_concurrent_sessions == 7
    assert app_cls.call_args.kwargs.get("fleet_dir_override") == str(fleet_dir)


def test_fleet_status_reads_recorded_config_path_and_passes_fleet_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_recorded_config_and_fleet_dir("status", tmp_path, monkeypatch)


def test_fleet_review_queue_reads_recorded_config_path_and_passes_fleet_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_recorded_config_and_fleet_dir("review-queue", tmp_path, monkeypatch)


def test_fleet_operator_queue_reads_recorded_config_path_and_passes_fleet_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_recorded_config_and_fleet_dir("operator-queue", tmp_path, monkeypatch)
