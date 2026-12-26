from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from charlie_work import cli
from charlie_work.command_result import CommandResult


@pytest.fixture(autouse=True)
def _priority_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        cli, "raise_supervisor_to_normal", lambda *_a, **_k: calls.append("raise"), raising=False
    )
    return calls


def test_cli_fleet_supervise_raises_priority_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, _priority_calls: list[str]
) -> None:
    def _fake(**_kwargs: Any) -> CommandResult:
        _priority_calls.append("dispatch")
        return CommandResult(True, "fleet supervisor complete", {})

    monkeypatch.setattr(cli, "run_fleet_supervise", _fake)

    assert cli.main(["fleet", "supervise"]) == 0
    assert _priority_calls == ["raise", "dispatch"]


def test_cli_fleet_supervise_loop_raises_priority_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, _priority_calls: list[str]
) -> None:
    def _fake(**_kwargs: Any) -> CommandResult:
        _priority_calls.append("dispatch")
        return CommandResult(True, "supervise-loop done", {})

    monkeypatch.setattr(cli, "run_fleet_supervise_loop", _fake)

    assert cli.main(["fleet", "supervise-loop"]) == 0
    assert _priority_calls == ["raise", "dispatch"]


def test_cli_fleet_supervise_parser() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(
        [
            "fleet",
            "supervise",
            "--limit",
            "2",
            "--repos",
            "a/b,c/d",
            "--poll-interval",
            "10",
            "--max-runtime",
            "60",
            "--merge",
        ]
    )
    assert args.command == "fleet"
    assert args.fleet_command == "supervise"
    assert args.limit == 2
    assert args.repos == "a/b,c/d"
    assert args.poll_interval == 10
    assert args.max_runtime == 60
    assert args.merge is True


def test_cli_fleet_supervise_command_runs_and_returns_ok(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_run_fleet_supervise(**kwargs: Any) -> CommandResult:
        captured["kwargs"] = kwargs
        return CommandResult(True, "fleet supervisor complete", {})

    monkeypatch.setattr(cli, "run_fleet_supervise", _fake_run_fleet_supervise)

    rc = cli.main(["fleet", "supervise", "--limit", "3", "--max-runtime", "120"])

    assert rc == 0
    assert captured["kwargs"]["limit"] == 3
    assert captured["kwargs"]["max_runtime_override"] == 120


def test_cli_maps_restart_requested_to_a_distinct_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_run_fleet_supervise(**_kwargs: Any) -> CommandResult:
        return CommandResult(
            True,
            "fleet supervisor complete",
            {"exit_reason": "self_deploy", "restart_requested": True},
        )

    monkeypatch.setattr(cli, "run_fleet_supervise", _fake_run_fleet_supervise)

    assert cli.main(["fleet", "supervise"]) == cli.EXIT_RESTART_REQUESTED


def test_cli_maps_a_deliberate_stop_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_run_fleet_supervise(**_kwargs: Any) -> CommandResult:
        return CommandResult(
            True,
            "fleet supervisor complete",
            {"exit_reason": "max_runtime", "restart_requested": False},
        )

    monkeypatch.setattr(cli, "run_fleet_supervise", _fake_run_fleet_supervise)

    assert cli.main(["fleet", "supervise"]) == 0


def test_cli_maps_restart_requested_even_on_a_failed_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_run_fleet_supervise(**_kwargs: Any) -> CommandResult:
        return CommandResult(
            False,
            "fleet supervisor aborted on pass 1: state file locked",
            {"exit_reason": "self_deploy", "restart_requested": True},
        )

    monkeypatch.setattr(cli, "run_fleet_supervise", _fake_run_fleet_supervise)

    assert cli.main(["fleet", "supervise"]) == cli.EXIT_RESTART_REQUESTED


def test_cli_maps_a_plain_failure_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_run_fleet_supervise(**_kwargs: Any) -> CommandResult:
        return CommandResult(
            False,
            "fleet supervisor aborted on pass 1: boom",
            {"exit_reason": "aborted", "restart_requested": False},
        )

    monkeypatch.setattr(cli, "run_fleet_supervise", _fake_run_fleet_supervise)

    assert cli.main(["fleet", "supervise"]) == 1


def test_cli_fleet_supervise_loop_forwards_args_after_the_separator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_run_fleet_supervise_loop(**kwargs: Any) -> CommandResult:
        captured["kwargs"] = kwargs
        return CommandResult(True, "supervise-loop done", {})

    monkeypatch.setattr(cli, "run_fleet_supervise_loop", _fake_run_fleet_supervise_loop)

    rc = cli.main(["fleet", "supervise-loop", "--max-relaunches", "2", "--", "--max-runtime", "0"])

    assert rc == 0
    assert captured["kwargs"]["max_relaunches"] == 2
    assert captured["kwargs"]["supervise_args"] == ("--max-runtime", "0")


def test_cli_fleet_supervise_loop_forwards_fleet_dir_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    def _fake_run_fleet_supervise_loop(**kwargs: Any) -> CommandResult:
        captured["kwargs"] = kwargs
        return CommandResult(True, "supervise-loop done", {})

    monkeypatch.setattr(cli, "run_fleet_supervise_loop", _fake_run_fleet_supervise_loop)

    rc = cli.main(["--fleet-dir", str(tmp_path), "fleet", "supervise-loop"])

    assert rc == 0
    assert captured["kwargs"]["fleet_dir_override"] == str(tmp_path)


def test_cli_fleet_stop_parser() -> None:
    parser = cli.build_parser()

    args = parser.parse_args(["fleet", "stop", "--drain"])
    assert args.command == "fleet"
    assert args.fleet_command == "stop"
    assert args.drain is True

    args = parser.parse_args(["fleet", "stop"])
    assert args.drain is False


def test_cli_fleet_stop_dispatches_to_run_fleet_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    def _fake_run_fleet_stop(args: Any) -> CommandResult:
        captured["args"] = args
        return CommandResult(True, "stop request recorded", {})

    monkeypatch.setattr(cli, "run_fleet_stop", _fake_run_fleet_stop)

    rc = cli.main(["--fleet-dir", str(tmp_path), "fleet", "stop", "--drain"])

    assert rc == 0
    assert captured["args"].drain is True
    assert captured["args"].fleet_dir == str(tmp_path)
