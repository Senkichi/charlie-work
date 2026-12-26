from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from _fleet_dispatch_fixtures import (
    _allocation_config,
    _make_fleet_json,
    _make_repo,
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
    _stub_fleet_config_retirement_sweep,
    scripted_lanes,
)
from charlie_work import layout
from charlie_work.config import (
    ConfigError,
    OrchestratorConfig,
)
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.fleet_lanes import LanePolicy
from charlie_work.instrumentation import query_events
from ci_fleet.runner_allocation import AllocationPlan
from ci_fleet.runner_allocation_pass import AllocationPassResult
from charlie_work.command_result import CommandResult


@patch("charlie_work.fleet_dispatch.emit_digest")
def test_fleet_loop_lane_failure_reaches_real_emit_digest(
    mock_emit_digest: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6-G / G-AC2: the lane-failure entry must reach the real ``emit_digest``
    sink, not just the raw ``digest["events"]`` list."""
    from charlie_work.config import NotifyConfig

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

    config_error = ConfigError(
        "unknown key(s) in config section 'cross_family': auto_verdict "
        "(valid: enabled, model, command)"
    )
    mock_app2 = MagicMock()
    mock_app2.loop.return_value = CommandResult(True, "repo2 loop complete", {})
    opener = scripted_lanes(
        {"owner/repo1": config_error, "owner/repo2": mock_app2},
        fleet_dir=fleet_dir,
    )

    global_config = OrchestratorConfig(
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        )
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=global_config,
        repos=None,
        limit=3,
        merge=True,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert result.data["repos"]["owner/repo1"]["ok"] is False

    assert mock_emit_digest.called is True
    emitted_digest = mock_emit_digest.call_args[0][1]
    matching = [e for e in emitted_digest.transitions if e.adapter_kind == "owner/repo1"]
    assert len(matching) == 1
    assert matching[0].health == "ERROR"
    assert "cross_family" in (matching[0].last_log_line or "")


def test_fleet_loop_dry_run_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    repo1 = tmp_path / "repo1"
    repo1.mkdir()
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/repo1": {
                "repo_root": str(repo1),
                "config_path": "orchestrator.config.yaml",
            }
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)

    mock_app = MagicMock()
    mock_app.loop.return_value = CommandResult(True, "repo1 loop complete", {})
    opener = scripted_lanes({"owner/repo1": mock_app}, fleet_dir=fleet_dir)

    fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        repos=None,
        limit=3,
        merge=True,
        dry_run=True,
        work_only=False,
        lane_opener=opener,
    )

    assert opener.calls == [("owner/repo1", LanePolicy(dry_run=True))]
    assert mock_app.loop.call_count == 1


def test_fleet_loop_digest_aggregation(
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
    mock_app1.loop.return_value = CommandResult(
        True,
        "repo1 loop complete",
        {
            "stalled": [{"session_id": "sess1", "issue_number": 123, "reason": "timeout"}],
            "errors": [],
        },
    )
    mock_app2.loop.return_value = CommandResult(
        True,
        "repo2 loop complete",
        {
            "stalled": [],
            "errors": [{"pr": 456, "error": "merge conflict"}],
        },
    )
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

    assert "digest" in result.data
    digest = result.data["digest"]
    assert "events" in digest
    assert len(digest["events"]) == 2

    event_repo_keys = {e["repo_key"] for e in digest["events"]}
    assert event_repo_keys == {"owner/repo1", "owner/repo2"}

    assert "orphan_sweep_calls" in digest
    assert digest["orphan_sweep_calls"] == 2


@patch("charlie_work.fleet_dispatch.run_allocation_pass")
def test_fleet_loop_actually_reaches_the_allocation_pass(
    mock_run_allocation_pass: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin the wiring, not just the pieces."""
    fleet_dir = tmp_path / "fleet"
    repo = _make_repo(tmp_path, "anchor", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/anchor": {
                "repo_root": str(repo),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(repo / ".var" / "charlie-work"),
            }
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)
    mock_app = MagicMock()
    mock_app.loop.return_value = CommandResult(True, "ok", {})
    opener = scripted_lanes({"owner/anchor": mock_app}, fleet_dir=fleet_dir)
    mock_run_allocation_pass.return_value = AllocationPassResult(
        ok=True,
        plan=AllocationPlan(budget=8, budget_reason="configured", targets=(), changes=()),
        notes=(),
    )

    fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=_allocation_config(enabled=True, managed_root="C:/actions-runners"),
        repos=None,
        limit=1,
        merge=False,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    from ci_fleet.charlie_work_adapter import UNATTENDED_ALLOCATION_SOURCE

    mock_run_allocation_pass.assert_called_once()
    assert mock_run_allocation_pass.call_args.kwargs["dry_run"] is False
    assert mock_run_allocation_pass.call_args.kwargs["source"] == UNATTENDED_ALLOCATION_SOURCE


@patch("charlie_work.fleet_dispatch.emit_digest")
@patch("charlie_work.fleet_dispatch.run_allocation_pass")
def test_fleet_loop_converged_pass_does_not_emit_digest(
    mock_run_allocation_pass: MagicMock,
    mock_emit_digest: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #610: a converged pass must not call emit_digest at all."""
    from dataclasses import replace

    from charlie_work.config import NotifyConfig

    fleet_dir = tmp_path / "fleet"
    repo = _make_repo(tmp_path, "anchor", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/anchor": {
                "repo_root": str(repo),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(repo / ".var" / "charlie-work"),
            }
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)
    mock_app = MagicMock()
    mock_app.loop.return_value = CommandResult(True, "ok", {})
    opener = scripted_lanes({"owner/anchor": mock_app}, fleet_dir=fleet_dir)
    mock_run_allocation_pass.return_value = AllocationPassResult(
        ok=True,
        plan=AllocationPlan(budget=8, budget_reason="configured", targets=(), changes=()),
        notes=("Senkichi/job-cannon: holding 4 surplus slot(s) - slack for 0/3 pass(es)",),
    )

    cfg = replace(
        _allocation_config(enabled=True, managed_root="C:/actions-runners"),
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        ),
    )

    fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=cfg,
        repos=None,
        limit=1,
        merge=False,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    mock_emit_digest.assert_not_called()


@patch("charlie_work.fleet_dispatch.emit_digest")
@patch("charlie_work.fleet_dispatch.run_allocation_pass")
def test_fleet_loop_empty_events_still_builds_digest_when_notify_on(
    mock_run_allocation_pass: MagicMock,
    mock_emit_digest: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #610: the genuinely new path this PR opens -- empty attention_events."""
    from dataclasses import replace

    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import _fleet_health_state_path

    fleet_dir = tmp_path / "fleet"
    repo = _make_repo(tmp_path, "anchor", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/anchor": {
                "repo_root": str(repo),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(repo / ".var" / "charlie-work"),
            }
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)
    mock_app = MagicMock()
    mock_app.loop.return_value = CommandResult(True, "ok", {})
    opener = scripted_lanes({"owner/anchor": mock_app}, fleet_dir=fleet_dir)
    mock_run_allocation_pass.return_value = AllocationPassResult(
        ok=True,
        plan=AllocationPlan(budget=8, budget_reason="configured", targets=(), changes=()),
        notes=(),
    )

    cfg = replace(
        _allocation_config(enabled=True, managed_root="C:/actions-runners"),
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        ),
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=cfg,
        repos=None,
        limit=1,
        merge=False,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    health_state = _fleet_health_state_path(str(fleet_dir))
    assert health_state.exists(), "digest-build path did not run on empty events"

    mock_emit_digest.assert_not_called()
    assert result.data["digest"]["emitted"] is False


@patch("charlie_work.fleet_dispatch.emit_digest")
def test_fleet_loop_gc_health_baseline_for_unregistered_repo(
    mock_emit_digest: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #1755: ``fleet_loop`` supplies the live fleet registry to the
    digest filter, so a persisted baseline key for a repo no longer in
    ``fleet.json`` is garbage-collected on the next pass instead of latching
    forever (the live ``owner/repo:-1`` ERROR entry)."""
    from charlie_work.config import NotifyConfig
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _load_fleet_health_state,
    )

    fleet_dir = tmp_path / "fleet"
    repo = _make_repo(tmp_path, "anchor", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/anchor": {
                "repo_root": str(repo),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(repo / ".var" / "charlie-work"),
            },
            "owner/missing": {
                "repo_root": str(tmp_path / "missing"),
                "config_path": "orchestrator.config.yaml",
                "state_dir": str(tmp_path / "missing" / ".var" / "charlie-work"),
            },
        },
    )
    _stub_fleet_config_retirement_sweep(monkeypatch)
    mock_app = MagicMock()
    mock_app.loop.return_value = CommandResult(True, "ok", {})
    opener = scripted_lanes({"owner/anchor": mock_app}, fleet_dir=fleet_dir)

    health_state = _fleet_health_state_path(str(fleet_dir))
    health_state.parent.mkdir(parents=True, exist_ok=True)
    health_state.write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {
                    "owner/ghost:-1": "ERROR",
                    "owner/missing:9": "ERROR",
                    "self-deploy:-1": "OK",
                },
            }
        ),
        encoding="utf-8",
    )

    global_config = OrchestratorConfig(
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        )
    )

    fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=global_config,
        repos=None,
        limit=1,
        merge=False,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert _load_fleet_health_state(health_state) == {
        "owner/missing:9": "ERROR",
        "self-deploy:-1": "OK",
    }


def test_fleet_loop_records_fleet_lane_completed_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work.fleet_paths import fleet_dir

    fleet_dir_path = tmp_path / "fleet"
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()
    _make_fleet_json(
        tmp_path,
        fleet_dir_path,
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
    mock_app1.loop.return_value = CommandResult(
        True, "repo1 loop complete", {"pass_skipped": False, "errored": False}
    )
    mock_app2.loop.return_value = CommandResult(
        True, "repo2 loop complete", {"pass_skipped": False, "errored": False}
    )
    opener = scripted_lanes(
        {"owner/repo1": mock_app1, "owner/repo2": mock_app2},
        fleet_dir=fleet_dir_path,
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir_path),
        global_config=None,
        repos=None,
        limit=3,
        merge=True,
        dry_run=False,
        work_only=False,
        lane_opener=opener,
    )

    assert result.data["repos"]["owner/repo1"]["ok"] is True
    assert result.data["repos"]["owner/repo2"]["ok"] is True

    fleet_state_path = layout.state_file_path(fleet_dir(override=str(fleet_dir_path)))
    events = query_events(fleet_state_path, kind="fleet_lane_completed")
    assert len(events) == 2, f"expected 2 fleet_lane_completed events, got {len(events)}"

    by_repo = {e["payload"]["repo_key"]: e for e in events}
    assert set(by_repo) == {"owner/repo1", "owner/repo2"}

    for repo_key, event in by_repo.items():
        assert event["payload"]["ok"] is True
        assert event["payload"]["pass_skipped"] is False
        assert event["payload"]["errored"] is False
        assert "loop complete" in event["payload"]["message"]
        assert event["repo"] == repo_key
