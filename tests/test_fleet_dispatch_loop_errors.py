from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from _fleet_dispatch_fixtures import (
    _make_fleet_json,
    _make_repo,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
    _per_repo_runtime_paths,
    _stub_fleet_config_retirement_sweep,
    scripted_lanes,
)
from charlie_work import layout
from charlie_work.fleet_dispatch import (
    _build_fleet_attention_digest,
    fleet_loop,
)
from charlie_work.fleet_lanes import REAL_LANE_PORTS, open_lane
from charlie_work.instrumentation import query_events
from charlie_work.github import GitHubError
from charlie_work.command_result import CommandResult


def test_fleet_loop_github_error_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/repo1": {
                "repo_root": str(repo1),
                "config_path": "orchestrator.config.yaml",
            },
            "owner/repo2": {
                "repo_root": str(repo2),
                "config_path": "orchestrator.config.yaml",
            },
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)

    mock_app1 = MagicMock()
    mock_app2 = MagicMock()
    mock_app1.loop.side_effect = GitHubError("API rate limit exceeded")
    mock_app2.loop.return_value = CommandResult(True, "repo2 loop complete", {})
    opener = scripted_lanes(
        {"owner/repo1": mock_app1, "owner/repo2": mock_app2},
        fleet_dir=fleet_dir,
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        repos=None,
        limit=3,
        merge=True,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert "repos" in result.data
    assert "owner/repo1" in result.data["repos"]
    assert "owner/repo2" in result.data["repos"]

    assert result.data["repos"]["owner/repo1"]["ok"] is False
    assert result.data["repos"]["owner/repo2"]["ok"] is True

    assert result.ok is False


def test_fleet_loop_unclassified_exception_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/repo1": {
                "repo_root": str(repo1),
                "config_path": "orchestrator.config.yaml",
            },
            "owner/repo2": {
                "repo_root": str(repo2),
                "config_path": "orchestrator.config.yaml",
            },
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)

    mock_app1 = MagicMock()
    mock_app2 = MagicMock()
    mock_app1.loop.side_effect = RuntimeError("provider response malformed")
    mock_app2.loop.return_value = CommandResult(True, "repo2 loop complete", {})
    opener = scripted_lanes(
        {"owner/repo1": mock_app1, "owner/repo2": mock_app2},
        fleet_dir=fleet_dir,
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        repos=None,
        limit=3,
        merge=True,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert "repos" in result.data
    assert "owner/repo1" in result.data["repos"]
    assert "owner/repo2" in result.data["repos"]

    assert result.data["repos"]["owner/repo1"]["ok"] is False
    assert result.data["repos"]["owner/repo2"]["ok"] is True
    assert mock_app2.loop.call_count == 1

    assert "fleet pass error" in result.data["repos"]["owner/repo1"].get("message", "")
    assert "RuntimeError" in result.data["repos"]["owner/repo1"]["message"]

    assert result.data["repos"]["owner/repo1"].get("errored") is True
    assert "errored" not in result.data["repos"]["owner/repo2"]

    assert result.ok is False


def test_fleet_loop_config_load_error_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    repo1 = _make_repo(tmp_path, "repo1", api_worker=None)
    (repo1 / "orchestrator.config.yaml").write_text(
        "cross_family:\n  auto_verdict: true\nruntime:\n  state_dir: .var/charlie-work\n",
        encoding="utf-8",
    )
    repo2 = _make_repo(tmp_path, "repo2", api_worker=None)
    repo1_state_dir = repo1 / ".var" / "charlie-work"
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/repo1": {
                "repo_root": str(repo1),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(repo1_state_dir),
            },
            "owner/repo2": {
                "repo_root": str(repo2),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(repo2 / ".var" / "charlie-work"),
            },
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)

    mock_runtime_paths = MagicMock(side_effect=_per_repo_runtime_paths)
    mock_app2 = MagicMock()
    mock_app2.loop.return_value = CommandResult(True, "repo2 loop complete", {})
    mock_app_class = MagicMock(return_value=mock_app2)
    mock_gh_class = MagicMock(return_value=MagicMock())
    ports = replace(
        REAL_LANE_PORTS,
        runtime_paths=mock_runtime_paths,
        GitHub=mock_gh_class,
        OrchestratorApp=mock_app_class,
    )
    opener = partial(
        open_lane,
        fleet_state_path=layout.state_file_path(fleet_dir),
        ports=ports,
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        repos=None,
        limit=3,
        merge=True,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert result.data["repos"]["owner/repo1"]["ok"] is False
    assert result.data["repos"]["owner/repo2"]["ok"] is True
    assert mock_app_class.call_count == 1
    assert mock_app2.loop.call_count == 1

    assert mock_runtime_paths.call_count == 1

    message = result.data["repos"]["owner/repo1"]["message"]
    assert "fleet pass error" in message
    assert "FieldError" in message
    assert "cross_family" in message

    digest_events = result.data["digest"]["events"]
    error_events = [e for e in digest_events if e.get("repo_key") == "owner/repo1"]
    assert len(error_events) == 1
    assert error_events[0]["type"] == "error"

    attention_digest = _build_fleet_attention_digest(digest_events)
    matching = [e for e in attention_digest.transitions if e.adapter_kind == "owner/repo1"]
    assert len(matching) == 1
    assert matching[0].health == "ERROR"
    assert "cross_family" in (matching[0].last_log_line or "")

    assert result.ok is False


def test_fleet_loop_real_unknown_config_key_reproduces_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    repo1 = _make_repo(tmp_path, "repo1", api_worker=None)
    (repo1 / "orchestrator.config.yaml").write_text(
        "labels:\n"
        "  ready: automated-ready\n"
        "  totally_unknown_key: true\n"
        "runtime:\n"
        "  state_dir: .var/charlie-work\n",
        encoding="utf-8",
    )
    repo1_state_dir = repo1 / ".var" / "charlie-work"
    repo2 = _make_repo(tmp_path, "repo2", api_worker=None)

    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/repo1": {
                "repo_root": str(repo1),
                "state_dir": str(repo1_state_dir),
                "config_path": "orchestrator.config.yaml",
            },
            "owner/repo2": {
                "repo_root": str(repo2),
                "state_dir": str(repo2 / ".var" / "charlie-work"),
                "config_path": "orchestrator.config.yaml",
            },
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)

    mock_runtime_paths = MagicMock(side_effect=_per_repo_runtime_paths)
    mock_app2 = MagicMock()
    mock_app2.loop.return_value = CommandResult(True, "repo2 loop complete", {})
    mock_app_class = MagicMock(return_value=mock_app2)
    mock_gh_class = MagicMock(return_value=MagicMock())
    ports = replace(
        REAL_LANE_PORTS,
        runtime_paths=mock_runtime_paths,
        GitHub=mock_gh_class,
        OrchestratorApp=mock_app_class,
    )
    opener = partial(
        open_lane,
        fleet_state_path=layout.state_file_path(fleet_dir),
        ports=ports,
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        repos=None,
        limit=3,
        merge=True,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert result.data["repos"]["owner/repo1"]["ok"] is False
    assert result.data["repos"]["owner/repo2"]["ok"] is True
    assert mock_app_class.call_count == 1
    assert mock_app2.loop.call_count == 1

    assert mock_runtime_paths.call_count == 1

    message = result.data["repos"]["owner/repo1"]["message"]
    assert "labels: expected known keys" in message
    assert "totally_unknown_key" in message

    state_path = layout.state_file_path(repo1_state_dir)
    recorded = query_events(state_path, kind="fleet_pass_config_error")
    assert len(recorded) == 1
    assert recorded[0]["level"] == "error"
    assert recorded[0]["payload"]["repo_key"] == "owner/repo1"
    assert "totally_unknown_key" in recorded[0]["payload"]["error"]

    attention_digest = _build_fleet_attention_digest(result.data["digest"]["events"])
    matching = [e for e in attention_digest.transitions if e.adapter_kind == "owner/repo1"]
    assert len(matching) == 1
    assert matching[0].health == "ERROR"
