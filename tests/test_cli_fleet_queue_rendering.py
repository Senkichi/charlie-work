"""Human-readable rendering for ``charlie fleet`` queue inspection commands."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from charlie_work import cli
from charlie_work.command_result import CommandResult


def _operator_queue_result(repos: dict[str, Any]) -> CommandResult:
    return CommandResult(
        True,
        f"fleet operator queue: {len(repos)} repo(s), 0 error(s)",
        {"repos": repos, "errors": []},
    )


def _review_queue_result(repos: dict[str, Any]) -> CommandResult:
    return CommandResult(
        True,
        f"fleet review queue: {len(repos)} repo(s), 0 error(s)",
        {"repos": repos, "errors": []},
    )


def test_fleet_operator_queue_plain_output_lists_items_from_each_repo(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _operator_queue_result(
        {
            "owner/zeta": {
                "depth": 1,
                "queue": [
                    {
                        "number": 202,
                        "title": "Restore runner allocation",
                        "escalation_reason": "provider_throttle_cap_exceeded",
                        "age_days": 0.5,
                    }
                ],
            },
            "owner/alpha": {
                "depth": 1,
                "queue": [
                    {
                        "number": 101,
                        "title": "Repair stale check escalation",
                        "escalation_reason": "dead_dispatched_worker_reap",
                        "age_days": 2.25,
                    }
                ],
            },
            "owner/empty": {"depth": 0, "queue": []},
        }
    )
    monkeypatch.setattr(cli, "run_fleet_operator_queue", MagicMock(return_value=result))

    rc = cli.main(["fleet", "operator-queue"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "fleet operator queue: 2 item(s) across 3 repo(s), 0 error(s)" in out
    assert "owner/alpha:" in out
    assert (
        "  #101 | Repair stale check escalation | reason: dead_dispatched_worker_reap | age: 2.25d"
        in out
    )
    assert "owner/zeta:" in out
    assert (
        "  #202 | Restore runner allocation | reason: provider_throttle_cap_exceeded | age: 0.5d"
        in out
    )
    assert "1 repo(s) with an empty operator queue" in out
    assert "owner/empty:" not in out


def test_fleet_operator_queue_plain_output_says_when_empty(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _operator_queue_result(
        {
            "owner/alpha": {"depth": 0, "queue": []},
            "owner/zeta": {"depth": 0, "queue": []},
        }
    )
    monkeypatch.setattr(cli, "run_fleet_operator_queue", MagicMock(return_value=result))

    rc = cli.main(["fleet", "operator-queue"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "fleet operator queue: 0 item(s) across 2 repo(s), 0 error(s) (empty)" in out
    assert "2 repo(s) with an empty operator queue" in out


def test_fleet_review_queue_plain_output_lists_items_from_each_repo(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _review_queue_result(
        {
            "owner/alpha": {
                "queue": [
                    {
                        "pr": 44,
                        "issue": 101,
                        "decision": "pending",
                        "mergeable": "MERGEABLE",
                        "mergeStateStatus": "CLEAN",
                    }
                ]
            },
            "owner/zeta": {
                "queue": [
                    {
                        "pr": 45,
                        "issue": 102,
                        "decision": "stale",
                        "mergeable": None,
                        "mergeStateStatus": "BLOCKED",
                    }
                ]
            },
            "owner/empty": {"queue": []},
        }
    )
    monkeypatch.setattr(cli, "run_fleet_review_queue", MagicMock(return_value=result))

    rc = cli.main(["fleet", "review-queue"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "fleet review queue: 2 item(s) across 3 repo(s), 0 error(s)" in out
    assert "owner/alpha:" in out
    assert (
        "  PR #44 | issue #101 | decision: pending | mergeable: MERGEABLE | merge state: CLEAN"
        in out
    )
    assert "owner/zeta:" in out
    assert "  PR #45 | issue #102 | decision: stale | merge state: BLOCKED" in out
    assert "1 repo(s) with an empty review queue" in out
    assert "owner/empty:" not in out


def test_fleet_operator_queue_plain_output_strips_control_characters_from_title(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _operator_queue_result(
        {
            "owner/alpha": {
                "depth": 1,
                "queue": [
                    {
                        "number": 101,
                        "title": "Reset \x1b[31m\nworker",
                        "escalation_reason": "dead_dispatched_worker_reap",
                        "age_days": 2.25,
                    }
                ],
            }
        }
    )
    monkeypatch.setattr(cli, "run_fleet_operator_queue", MagicMock(return_value=result))

    rc = cli.main(["fleet", "operator-queue"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "  #101 | Reset [31m worker | reason: dead_dispatched_worker_reap | age: 2.25d" in out


def test_fleet_operator_queue_plain_output_prints_errors_before_empty_repo_close(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = CommandResult(
        False,
        "fleet operator queue: 1 repo(s), 1 error(s)",
        {
            "repos": {"owner/alpha": {"depth": 0, "queue": []}},
            "errors": [{"repo_key": "owner/bad", "error": "repo root missing"}],
        },
    )
    monkeypatch.setattr(cli, "run_fleet_operator_queue", MagicMock(return_value=result))

    rc = cli.main(["fleet", "operator-queue"])

    assert rc == 1
    out = capsys.readouterr().out
    errors_at = out.index("Errors:")
    assert "  owner/bad: repo root missing" in out
    close_at = out.index("1 repo(s) with an empty operator queue")
    assert errors_at < close_at


def test_fleet_operator_queue_json_output_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _operator_queue_result(
        {
            "owner/alpha": {
                "depth": 1,
                "queue": [
                    {
                        "number": 101,
                        "title": "Repair stale check escalation",
                        "escalation_reason": "dead_dispatched_worker_reap",
                        "age_days": 2.25,
                    }
                ],
            }
        }
    )
    monkeypatch.setattr(cli, "run_fleet_operator_queue", MagicMock(return_value=result))

    rc = cli.main(["--json", "fleet", "operator-queue"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": result.ok,
        "message": result.message,
        "data": result.data,
    }


def test_fleet_review_queue_json_output_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = _review_queue_result(
        {
            "owner/alpha": {
                "queue": [
                    {
                        "pr": 44,
                        "issue": 101,
                        "decision": "pending",
                        "mergeable": "MERGEABLE",
                        "mergeStateStatus": "CLEAN",
                    }
                ]
            }
        }
    )
    monkeypatch.setattr(cli, "run_fleet_review_queue", MagicMock(return_value=result))

    rc = cli.main(["--json", "fleet", "review-queue"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": result.ok,
        "message": result.message,
        "data": result.data,
    }
