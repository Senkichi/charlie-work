from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from charlie_work import cli
from charlie_work.command_result import CommandResult


def test_run_fleet_work_loud_on_absent_global_layer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fleet_loop_mock = MagicMock(return_value=CommandResult(True, "pass ok", {"repos": {}}))
    monkeypatch.setattr(cli, "fleet_loop", fleet_loop_mock)

    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(tmp_path), "fleet", "work", "--limit", "1"]
    )
    result = cli.run_fleet_work(args)

    out = capsys.readouterr().out
    assert "config load failed" in out, (
        "an absent global layer must be printed, not silently defaulted"
    )
    assert str(tmp_path / "config.yaml") in out, (
        "the expected global config path must appear in the failure message"
    )
    assert "absent" in out, "an absent layer must read as absent in the message"

    assert result.ok is True
    assert fleet_loop_mock.call_count == 1
    assert fleet_loop_mock.call_args.kwargs.get("global_config") is not None, (
        "fleet_loop must NOT receive global_config=None when the global layer "
        "is absent -- the per-repo config must survive the fallback, not be "
        "discarded with the global layer (#623 silent-disable regression)"
    )


def test_run_fleet_work_fallback_preserves_per_repo_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "orchestrator.config.yaml").write_text(
        "notify:\n  enabled: true\n", encoding="utf-8"
    )
    monkeypatch.chdir(repo_dir)
    fleet_empty = tmp_path / "fleet"
    fleet_empty.mkdir()

    fleet_loop_mock = MagicMock(return_value=CommandResult(True, "pass ok", {"repos": {}}))
    monkeypatch.setattr(cli, "fleet_loop", fleet_loop_mock)

    args = cli.build_parser().parse_args(
        ["--fleet-dir", str(fleet_empty), "fleet", "work", "--limit", "1"]
    )
    result = cli.run_fleet_work(args)

    out = capsys.readouterr().out
    assert "config load failed" in out, (
        "the absent global layer must still be printed even when per-repo config is preserved"
    )

    assert result.ok is True
    passed_config = fleet_loop_mock.call_args.kwargs.get("global_config")
    assert passed_config is not None, (
        "the per-repo config must survive the require_global fallback, not be "
        "discarded with the absent global layer"
    )
    assert getattr(passed_config.notify, "enabled", False) is True, (
        "the per-repo notify.enabled=True must survive the require_global "
        "fallback, not revert to the dataclass default False (#623 regression)"
    )
