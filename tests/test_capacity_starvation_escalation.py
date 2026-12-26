from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from charlie_work import layout
from charlie_work.capacity_starvation_escalation import (
    RunnerCapacityEscalationConfig,
    _load_capacity_starvation_state,
    _starved_repos_from_plan,
    detect_capacity_starvation_escalation,
)
from charlie_work.config import (
    ConfigError,
    OrchestratorConfig,
    RunnerAllocationConfig,
    RunnerScalingConfig,
    load_config,
)
from charlie_work.global_config import load_layered_config
from charlie_work.fleet_dispatch import (
    _build_fleet_attention_digest,
    _run_fleet_allocation_prologue,
)
from charlie_work.instrumentation import query_events
from ci_fleet.runner_allocation import AllocationPlan, RepoTarget
from ci_fleet.runner_allocation_pass import AllocationPassResult


def _write_config(config_file: Path, content: str) -> None:
    config_file.write_text(content, encoding="utf-8")


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


_BASE_YAML = """\
labels:
  ready: automated-ready
  queued: agent:queued
  in_progress: agent:in-progress
runtime:
  state_dir: .var/charlie-work
"""


def _make_repo(tmp_path: Path, name: str, *, api_worker: str | None) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    config = repo / "orchestrator.config.yaml"
    content = _BASE_YAML
    if api_worker is not None:
        content += "\n" + api_worker
    config.write_text(content, encoding="utf-8")
    (repo / ".var" / "charlie-work").mkdir(parents=True)
    return repo


def _make_fleet_json(tmp_path: Path, fleet_dir: Path, repos: dict[str, dict[str, Any]]) -> None:
    fleet_json = fleet_dir / "fleet.json"
    fleet_json.parent.mkdir(parents=True, exist_ok=True)
    registry = {"version": 1, "repos": repos}
    fleet_json.write_text(json.dumps(registry, indent=2), encoding="utf-8")


def _starved_plan(
    *,
    budget: int = 8,
    repo: str = "Senkichi/charlie-work",
    demand: int = 5,
    capacity: int = 2,
    running: int = 2,
    other_running: int = 4,
) -> AllocationPlan:
    targets = (
        RepoTarget(repo=repo, target=running, running=running, demand=demand, capacity=capacity),
        RepoTarget(
            repo="Senkichi/job-cannon",
            target=other_running,
            running=other_running,
            demand=0,
            capacity=5,
        ),
    )
    return AllocationPlan(budget=budget, budget_reason="configured", targets=targets, changes=())


def _escalation_config(**overrides: Any) -> RunnerCapacityEscalationConfig:
    return RunnerCapacityEscalationConfig(**overrides)


def test_runner_capacity_escalation_accepts_valid_config(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
runner_capacity_escalation:
  enabled: false
  starvation_escalation_minutes: 30
""",
    )
    config = load_config(config_file)
    assert config.runner_capacity_escalation.enabled is False
    assert config.runner_capacity_escalation.starvation_escalation_minutes == 30


def test_runner_capacity_escalation_enabled_rejects_non_bool(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
runner_capacity_escalation:
  enabled: "true"
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^runner_capacity_escalation\.enabled: expected bool, got 'true' \(str\)$",
    ):
        load_config(config_file)


def test_runner_capacity_escalation_starvation_escalation_minutes_rejects_non_int(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
runner_capacity_escalation:
  starvation_escalation_minutes: true
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^runner_capacity_escalation\.starvation_escalation_minutes: expected int, got True \(bool\)$",
    ):
        load_config(config_file)


def test_runner_capacity_escalation_starvation_escalation_minutes_rejects_non_positive(
    tmp_path: Path,
) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    _write_config(
        config_file,
        """
runner_capacity_escalation:
  starvation_escalation_minutes: 0
""",
    )
    with pytest.raises(
        ConfigError,
        match=r"^runner_capacity_escalation\.starvation_escalation_minutes: expected >= 1, got 0$",
    ):
        load_config(config_file)


def test_load_layered_config_rejects_per_repo_runner_capacity_escalation(
    tmp_path: Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text(
        "runner_capacity_escalation:\n  enabled: true\n", encoding="utf-8"
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_config(
        repo_root / "orchestrator.config.yaml",
        "runner_capacity_escalation:\n  enabled: true\n  starvation_escalation_minutes: 2\n",
    )

    with pytest.raises(ConfigError, match="host-wide only"):
        load_layered_config(repo_root, fleet_dir_override=str(fleet))


def test_load_layered_config_accepts_global_runner_capacity_escalation(
    tmp_path: Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text(
        "runner_capacity_escalation:\n  enabled: false\n  starvation_escalation_minutes: 30\n",
        encoding="utf-8",
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    config = load_layered_config(repo_root, fleet_dir_override=str(fleet))
    assert config.runner_capacity_escalation.enabled is False
    assert config.runner_capacity_escalation.starvation_escalation_minutes == 30


def test_capacity_escalation_first_starved_pass_records_but_does_not_escalate(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"
    now = datetime.now(UTC)

    events = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(),
        dry_run=False,
        now=now,
    )

    assert events == []
    state = _load_capacity_starvation_state(
        layout.capacity_starvation_state_path(override=str(fleet_dir))
    )
    assert "Senkichi/charlie-work" in state
    assert state["Senkichi/charlie-work"]["escalated"] is False
    assert query_events(fleet_state_path, kind="runner_capacity_starvation_escalation") == []


def test_capacity_escalation_fires_after_sustained_window(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"
    start = datetime.now(UTC)

    detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(starvation_escalation_minutes=15),
        dry_run=False,
        now=start,
    )

    events_below = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(starvation_escalation_minutes=15),
        dry_run=False,
        now=start + timedelta(minutes=5),
    )
    assert events_below == []

    events = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(starvation_escalation_minutes=15),
        dry_run=False,
        now=start + timedelta(minutes=16),
    )

    assert len(events) == 1
    assert events[0]["type"] == "runner_capacity_starvation_escalation"
    assert events[0]["repo"] == "Senkichi/charlie-work"
    assert events[0]["demand"] == 5
    assert events[0]["capacity"] == 2
    assert events[0]["spare_budget"] == 2
    assert "provision" in events[0]["reason"]

    rows = query_events(fleet_state_path, kind="runner_capacity_starvation_escalation")
    assert len(rows) == 1
    assert rows[0]["repo"] == "Senkichi/charlie-work"
    assert rows[0]["payload"]["demand"] == 5
    assert rows[0]["level"] == "error"

    state = _load_capacity_starvation_state(
        layout.capacity_starvation_state_path(override=str(fleet_dir))
    )
    assert state["Senkichi/charlie-work"]["escalated"] is True


def test_capacity_escalation_is_edge_triggered_does_not_refire(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"
    start = datetime.now(UTC)
    cfg = _escalation_config(starvation_escalation_minutes=10)

    detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=cfg,
        dry_run=False,
        now=start,
    )
    fired = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=cfg,
        dry_run=False,
        now=start + timedelta(minutes=11),
    )
    assert len(fired) == 1

    for minutes in (12, 20, 30):
        silent = detect_capacity_starvation_escalation(
            _starved_plan(),
            fleet_dir_override=str(fleet_dir),
            fleet_state_path=fleet_state_path,
            escalation_config=cfg,
            dry_run=False,
            now=start + timedelta(minutes=minutes),
        )
        assert silent == []

    rows = query_events(fleet_state_path, kind="runner_capacity_starvation_escalation")
    assert len(rows) == 1


def test_capacity_escalation_recovery_resets_window(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"
    start = datetime.now(UTC)
    cfg = _escalation_config(starvation_escalation_minutes=10)

    detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=cfg,
        dry_run=False,
        now=start,
    )
    detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=cfg,
        dry_run=False,
        now=start + timedelta(minutes=11),
    )
    state = _load_capacity_starvation_state(
        layout.capacity_starvation_state_path(override=str(fleet_dir))
    )
    assert "Senkichi/charlie-work" in state

    recovered_plan = AllocationPlan(
        budget=8,
        budget_reason="configured",
        targets=(
            RepoTarget(
                repo="Senkichi/charlie-work",
                target=2,
                running=2,
                demand=2,
                capacity=2,
            ),
            RepoTarget(
                repo="Senkichi/job-cannon",
                target=4,
                running=4,
                demand=0,
                capacity=5,
            ),
        ),
        changes=(),
    )
    detect_capacity_starvation_escalation(
        recovered_plan,
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=cfg,
        dry_run=False,
        now=start + timedelta(minutes=12),
    )
    state = _load_capacity_starvation_state(
        layout.capacity_starvation_state_path(override=str(fleet_dir))
    )
    assert "Senkichi/charlie-work" not in state

    events = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=cfg,
        dry_run=False,
        now=start + timedelta(minutes=13),
    )
    assert events == []
    state = _load_capacity_starvation_state(
        layout.capacity_starvation_state_path(override=str(fleet_dir))
    )
    assert state["Senkichi/charlie-work"]["escalated"] is False


def test_capacity_escalation_inert_in_dry_run(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"
    now = datetime.now(UTC)

    events = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(starvation_escalation_minutes=1),
        dry_run=True,
        now=now,
    )

    assert events == []
    assert not layout.capacity_starvation_state_path(override=str(fleet_dir)).exists()
    assert query_events(fleet_state_path, kind="runner_capacity_starvation_escalation") == []


def test_capacity_escalation_disabled_emits_nothing(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"
    now = datetime.now(UTC)

    events = detect_capacity_starvation_escalation(
        _starved_plan(),
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(enabled=False),
        dry_run=False,
        now=now,
    )

    assert events == []
    assert not layout.capacity_starvation_state_path(override=str(fleet_dir)).exists()


def test_capacity_escalation_no_slack_budget_is_not_starvation(tmp_path: Path) -> None:
    plan = _starved_plan(budget=6)
    fleet_dir = tmp_path / "fleet"
    fleet_state_path = fleet_dir / "state.json"

    starved = _starved_repos_from_plan(plan)
    assert starved == []

    events = detect_capacity_starvation_escalation(
        plan,
        fleet_dir_override=str(fleet_dir),
        fleet_state_path=fleet_state_path,
        escalation_config=_escalation_config(starvation_escalation_minutes=1),
        dry_run=False,
        now=datetime.now(UTC),
    )
    assert events == []


def test_capacity_escalation_surfaces_in_operator_digest() -> None:
    events = [
        {
            "repo_key": "fleet",
            "type": "runner_capacity_starvation_escalation",
            "repo": "Senkichi/charlie-work",
            "demand": 5,
            "capacity": 2,
            "running": 2,
            "spare_budget": 2,
            "reason": "Senkichi/charlie-work: CI demand 5 exceeds 2 runners",
        }
    ]
    digest = _build_fleet_attention_digest(events)
    assert len(digest.transitions) == 1
    entry = digest.transitions[0]
    assert entry.health == "ERROR"
    assert entry.adapter_kind == "Senkichi/charlie-work"
    assert "exceeds 2 runners" in (entry.last_log_line or "")


def test_capacity_escalation_wired_into_allocation_prologue(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    repo = _make_repo(tmp_path, "anchor", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {"owner/anchor": {"repo_root": str(repo), "state_dir": str(repo / ".var")}},
    )
    plan = _starved_plan(
        repo="owner/anchor", budget=8, demand=5, capacity=2, running=2, other_running=4
    )
    result = AllocationPassResult(ok=True, plan=plan)

    config = OrchestratorConfig(
        runner_allocation=RunnerAllocationConfig(enabled=True, managed_root="C:/actions-runners"),
        runner_scaling=RunnerScalingConfig(managed_root="C:/fallback-root"),
        runner_capacity_escalation=_escalation_config(starvation_escalation_minutes=10),
    )

    with (
        patch("charlie_work.fleet_dispatch.run_allocation_pass", return_value=result),
        patch("charlie_work.fleet_dispatch.GitHub"),
    ):
        events = _run_fleet_allocation_prologue(str(fleet_dir), config, dry_run=False)
    assert events == []

    state_path = layout.capacity_starvation_state_path(override=str(fleet_dir))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "generated_at": _iso(datetime.now(UTC) - timedelta(minutes=11)),
                "repos": {
                    "owner/anchor": {
                        "starved_since": _iso(datetime.now(UTC) - timedelta(minutes=11)),
                        "escalated": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    with (
        patch("charlie_work.fleet_dispatch.run_allocation_pass", return_value=result),
        patch("charlie_work.fleet_dispatch.GitHub"),
    ):
        events = _run_fleet_allocation_prologue(str(fleet_dir), config, dry_run=False)

    types = [e["type"] for e in events]
    assert "runner_capacity_starvation_escalation" in types
    esc = next(e for e in events if e["type"] == "runner_capacity_starvation_escalation")
    assert esc["repo"] == "owner/anchor"

    rows = query_events(fleet_dir / "state.json", kind="runner_capacity_starvation_escalation")
    assert len(rows) == 1
    assert rows[0]["repo"] == "owner/anchor"


def test_capacity_escalation_prologue_inert_when_section_disabled(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    repo = _make_repo(tmp_path, "anchor", api_worker=None)
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {"owner/anchor": {"repo_root": str(repo), "state_dir": str(repo / ".var")}},
    )
    plan = _starved_plan(repo="owner/anchor")
    result = AllocationPassResult(ok=True, plan=plan)
    config = OrchestratorConfig(
        runner_allocation=RunnerAllocationConfig(enabled=True, managed_root="C:/actions-runners"),
        runner_scaling=RunnerScalingConfig(managed_root="C:/fallback-root"),
        runner_capacity_escalation=_escalation_config(enabled=False),
    )

    with (
        patch("charlie_work.fleet_dispatch.run_allocation_pass", return_value=result),
        patch("charlie_work.fleet_dispatch.GitHub"),
    ):
        events = _run_fleet_allocation_prologue(str(fleet_dir), config, dry_run=False)

    assert all(e["type"] != "runner_capacity_starvation_escalation" for e in events)
    assert not layout.capacity_starvation_state_path(override=str(fleet_dir)).exists()
