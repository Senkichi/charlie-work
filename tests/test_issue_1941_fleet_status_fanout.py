from __future__ import annotations

import argparse
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from charlie_work import cli, fleet_status
from charlie_work.config import OrchestratorConfig
from charlie_work.github import GitHubError
from charlie_work.command_result import CommandResult


def _fleet_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_by_repo: dict[str, Callable[[], CommandResult]],
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    entries: dict[str, dict] = {}
    for repo_key in status_by_repo:
        repo_root = tmp_path / repo_key.replace("/", "-")
        repo_root.mkdir()
        entries[repo_key] = {
            "repo_root": str(repo_root),
            "name_with_owner": repo_key,
            "config_path": str(repo_root / "orchestrator.config.yaml"),
            "state_dir": str(repo_root / ".var" / "charlie-work"),
            "first_seen": "2026-09-26T00:00:00Z",
            "last_seen": "2026-09-26T00:00:00Z",
        }
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": entries}, indent=2), encoding="utf-8"
    )

    key_by_root = {entry["repo_root"]: key for key, entry in entries.items()}

    monkeypatch.setattr(
        "charlie_work.registered_repos.load_layered_config", lambda *a, **k: OrchestratorConfig()
    )
    monkeypatch.setattr(fleet_status, "runtime_paths", lambda *a, **k: MagicMock())
    monkeypatch.setattr(fleet_status, "github_client_for", lambda *a, **k: MagicMock())

    def _app(repo_root: Path, *_args: object, **_kwargs: object) -> MagicMock:
        app = MagicMock()
        behavior = status_by_repo[key_by_root[str(repo_root)]]
        app.status.side_effect = lambda **_kw: behavior()
        return app

    monkeypatch.setattr(fleet_status, "OrchestratorApp", _app)
    monkeypatch.setattr(fleet_status, "compute_api_worker_fleet_report", lambda *a, **k: None)


def _args() -> argparse.Namespace:
    return cli.build_parser().parse_args(["fleet", "status"])


def test_fleet_status_runs_repo_status_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both_entered = threading.Event()
    entered: list[str] = []

    def _gated(repo_key: str):
        def _status() -> CommandResult:
            entered.append(repo_key)
            if len(entered) == 2:
                both_entered.set()
            both_entered.wait(timeout=10)
            return CommandResult(True, "ok", {"repo": repo_key})

        return _status

    _fleet_env(
        tmp_path,
        monkeypatch,
        {
            "owner/a": _gated("owner/a"),
            "owner/b": _gated("owner/b"),
        },
    )

    start = time.monotonic()
    result = cli.run_fleet_status(_args())
    elapsed = time.monotonic() - start

    assert result.ok is True
    assert set(result.data["repos"]) == {"owner/a", "owner/b"}
    assert elapsed < 8.0, (
        f"fleet status took {elapsed:.1f}s — per-repo status() calls are not "
        "running concurrently (serial walk would take ~20s here)"
    )


def test_fleet_status_repo_timeout_lands_in_stale_not_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def _wedged() -> CommandResult:
        release.wait(6)
        return CommandResult(True, "ok", {"repo": "owner/wedged"})

    _fleet_env(
        tmp_path,
        monkeypatch,
        {
            "owner/fast": lambda: CommandResult(True, "ok", {"repo": "owner/fast"}),
            "owner/wedged": _wedged,
        },
    )
    monkeypatch.setattr(fleet_status, "FLEET_STATUS_REPO_TIMEOUT_SECONDS", 0.5)

    start = time.monotonic()
    try:
        result = cli.run_fleet_status(_args())
    finally:
        release.set()
    elapsed = time.monotonic() - start

    assert result.ok is True
    assert elapsed < 5.0, (
        f"fleet status took {elapsed:.1f}s — the wedged repo blocked the "
        "aggregate instead of being cut at the per-repo budget"
    )
    assert "owner/fast" in result.data["repos"]
    assert "owner/wedged" not in result.data["repos"]
    stale_by_key = {s["repo_key"]: s for s in result.data["stale"]}
    assert stale_by_key["owner/wedged"]["reason"] == "status_timeout"
    assert stale_by_key["owner/wedged"]["repo_root"]
    assert result.data["errors"] == []
    assert "1 stale(s)" in result.message


def test_fleet_status_timeout_does_not_starve_completed_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def _wedged() -> CommandResult:
        release.wait(6)
        return CommandResult(True, "ok", {"repo": "owner/a-wedged"})

    _fleet_env(
        tmp_path,
        monkeypatch,
        {
            "owner/a-wedged": _wedged,
            "owner/z-fast": lambda: CommandResult(True, "ok", {"repo": "owner/z-fast"}),
        },
    )
    monkeypatch.setattr(fleet_status, "FLEET_STATUS_REPO_TIMEOUT_SECONDS", 0.5)

    try:
        result = cli.run_fleet_status(_args())
    finally:
        release.set()

    assert result.ok is True
    assert "owner/z-fast" in result.data["repos"]
    assert "owner/a-wedged" not in result.data["repos"]
    assert {s["repo_key"] for s in result.data["stale"]} == {"owner/a-wedged"}


def test_fleet_status_worker_exception_routes_to_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom() -> CommandResult:
        raise GitHubError("gh exploded")

    _fleet_env(
        tmp_path,
        monkeypatch,
        {
            "owner/bad": _boom,
            "owner/good": lambda: CommandResult(True, "ok", {"repo": "owner/good"}),
        },
    )

    result = cli.run_fleet_status(_args())

    assert result.ok is False
    assert "owner/good" in result.data["repos"]
    errors_by_key = {e["repo_key"]: e for e in result.data["errors"]}
    assert errors_by_key["owner/bad"]["error"] == "gh exploded"
    assert result.data["stale"] == []


def test_fleet_status_worker_timeout_error_routes_to_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _timeout() -> CommandResult:
        raise TimeoutError("gh timed out")

    _fleet_env(
        tmp_path,
        monkeypatch,
        {
            "owner/bad": _timeout,
            "owner/good": lambda: CommandResult(True, "ok", {"repo": "owner/good"}),
        },
    )
    monkeypatch.setattr(fleet_status, "FLEET_STATUS_REPO_TIMEOUT_SECONDS", 0.5)

    result = cli.run_fleet_status(_args())

    assert result.ok is False
    assert "owner/good" in result.data["repos"]
    errors_by_key = {e["repo_key"]: e for e in result.data["errors"]}
    assert errors_by_key["owner/bad"]["error"] == "gh timed out"
    assert result.data["stale"] == []


def test_fleet_status_reexported_from_cli() -> None:
    assert cli.run_fleet_status is fleet_status.run_fleet_status
    assert cli.FLEET_STATUS_REPO_TIMEOUT_SECONDS is (
        fleet_status.FLEET_STATUS_REPO_TIMEOUT_SECONDS
    )
