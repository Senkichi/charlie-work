from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from _supervise_fixtures import (
    _make_fake_runner,
    no_fleet_live_sessions as no_fleet_live_sessions,
)
from charlie_work import layout
from charlie_work.subprocess_runner import RunResult
from charlie_work.supervise import (
    SelfDeployResult,
    _parse_marker_timestamp,
    _pending_sync_marker_path,
    self_deploy,
)


def test_self_deploy_defers_sync_when_fleet_runners_active(
    tmp_path: Path, monkeypatch: Any
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
            RunResult(0, "", ""),
        ]
    )

    def _fake_count(_fleet_dir_override: str | None) -> tuple[int, list[str]]:
        return 2, []

    monkeypatch.setattr("charlie_work.fleet_registry.count_fleet_live_sessions", _fake_count)

    result = self_deploy(tmp_path, run_command=runner)
    assert result == SelfDeployResult(
        ok=True,
        pulled=True,
        changed=True,
        synced=False,
        head_changed=False,
        from_sha="abc123",
        to_sha="def456",
        message="sync deferred: 2 runners active",
        deferred=True,
    )
    assert all(c[0] != ["uv", "sync", "--locked", "--inexact"] for c in calls)
    assert all(c[0][:2] != ["git", "merge"] for c in calls)
    assert [c[0] for c in calls] == [
        ["git", "rev-parse", "HEAD"],
        ["git", "fetch", "origin", "main"],
        ["git", "rev-parse", "origin/main"],
        ["git", "merge-base", "--is-ancestor", "def456", "HEAD"],
        ["git", "diff", "--name-only", "abc123..def456"],
    ]

    marker_path = _pending_sync_marker_path(layout.default_state_root(tmp_path))
    assert marker_path.exists()
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["from_sha"] == "abc123"
    assert marker["to_sha"] == "def456"
    assert _parse_marker_timestamp(marker["written_at"]) is not None
    assert "starved_notified" not in marker


def test_self_deploy_deferred_marker_replay_defers_again_without_merging(
    tmp_path: Path, monkeypatch: Any
) -> None:
    marker_path = _pending_sync_marker_path(layout.default_state_root(tmp_path))
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(
        json.dumps({"from_sha": "abc123", "to_sha": "def456"}), encoding="utf-8"
    )

    monkeypatch.setattr(
        "charlie_work.fleet_registry.count_fleet_live_sessions",
        lambda _fleet_dir_override: (1, []),
    )
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "uv.lock\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner)

    assert result.ok is True
    assert result.deferred is True
    assert result.head_changed is False
    assert all(c[0][:2] != ["git", "merge"] for c in calls)
    assert all(c[0] != ["uv", "sync", "--locked", "--inexact"] for c in calls)
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["to_sha"] == "def456"


def test_self_deploy_defers_via_host_sessions_port(
    tmp_path: Path, fake_host: Any, no_fleet_live_sessions: None
) -> None:
    from charlie_work.host.fakes import FakeSessionCounter

    counter = FakeSessionCounter(fleet_workers=(2, []))
    fake_host(sessions=counter)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
            RunResult(0, "", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner)

    assert result.deferred is True
    assert result.synced is False
    assert result.head_changed is False
    assert result.message == "sync deferred: 2 runners active"
    assert all(c[0][:2] != ["git", "merge"] for c in calls)
    assert all(c[0] != ["uv", "sync", "--locked", "--inexact"] for c in calls)
    assert counter.calls == [("fleet_live_workers", (None,))]


def test_self_deploy_honors_state_root_override(tmp_path: Path, monkeypatch: Any) -> None:
    custom_state_root = tmp_path / ".var" / "devin-orchestrator"

    def _fake_count(_fleet_dir_override: str | None) -> tuple[int, list[str]]:
        return 1, []

    monkeypatch.setattr("charlie_work.fleet_registry.count_fleet_live_sessions", _fake_count)

    runner, _ = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
        ]
    )

    result = self_deploy(tmp_path, state_root=custom_state_root, run_command=runner)
    assert result.deferred is True
    assert _pending_sync_marker_path(custom_state_root).exists()
    assert not _pending_sync_marker_path(layout.default_state_root(tmp_path)).exists()


def test_self_deploy_proceeds_when_zero_fleet_runners(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    runner, calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner)
    assert result.ok is True
    assert result.pulled is True
    assert result.changed is True
    assert result.synced is True
    assert result.head_changed is True
    assert result.from_sha == "abc123"
    assert result.to_sha == "def456"
    assert "updated and synced" in result.message
    assert calls[-1][0] == ["uv", "sync", "--locked", "--inexact"]
    assert not _pending_sync_marker_path(layout.default_state_root(tmp_path)).exists()


def test_self_deploy_retries_sync_after_deferral(
    tmp_path: Path, monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    live_counts = iter([2, 0])

    def _fake_count(_fleet_dir_override: str | None) -> tuple[int, list[str]]:
        return next(live_counts), []

    monkeypatch.setattr("charlie_work.fleet_registry.count_fleet_live_sessions", _fake_count)

    first_runner, first_calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nuv.lock\n", ""),
            RunResult(0, "", ""),
        ]
    )

    first = self_deploy(tmp_path, run_command=first_runner)
    assert first.synced is False
    assert first.head_changed is False
    assert first.message == "sync deferred: 2 runners active"

    marker_path = _pending_sync_marker_path(layout.default_state_root(tmp_path))
    assert marker_path.exists()

    second_runner, second_calls = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "uv.lock\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
        ]
    )

    second = self_deploy(tmp_path, run_command=second_runner)
    assert second == SelfDeployResult(
        ok=True,
        pulled=True,
        changed=True,
        synced=True,
        head_changed=True,
        from_sha="abc123",
        to_sha="def456",
        message="updated and synced: def456",
    )
    assert ["git", "merge", "--ff-only", "origin/main"] in [c[0] for c in second_calls]
    assert second_calls[-1][0] == ["uv", "sync", "--locked", "--inexact"]
    assert not marker_path.exists()


def test_self_deploy_loud_warning_on_repeated_deferral(
    tmp_path: Path, monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "charlie_work.fleet_registry.count_fleet_live_sessions",
        lambda _fleet_dir_override: (3, []),
    )

    marker_path = _pending_sync_marker_path(layout.default_state_root(tmp_path))
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(
        json.dumps({"from_sha": "abc123", "to_sha": "def456"}), encoding="utf-8"
    )

    runner, _ = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner)
    assert result.synced is False
    assert result.head_changed is False
    assert "3 runners active" in result.message
    assert marker_path.exists()

    out = capsys.readouterr().out
    assert "WARNING: pending dependency sync still deferred" in out
    assert "3 runners active" in out
    assert "abc123..def456" in out
