"""A fleet.json entry that is not a JSON object is skipped and reported, never a crash.

Issue 3344 made a non-mapping ``repos`` value read as an empty registry, but
one damaged entry inside an otherwise valid ``repos`` mapping (a string, a
list, a number or null) still reached ``entry.get`` in every registry walker
and raised ``AttributeError``, aborting the whole Fleet pass. These tests pin
the contract: each read skips the entry with one warning naming its key and
the shape found, the other repos are still served, and fleet.json itself is
left as it was.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
import yaml

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _allocation_config,
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _fleet_registry_fixtures import _run
from _local_lane_fixtures import _init_repo
from charlie_work.config import OrchestratorConfig, RunnersConfig, RunnerScalingConfig
from charlie_work.fleet_dispatch import (
    _run_fleet_allocation_prologue,
    _run_fleet_autoscale_prologue,
    _run_fleet_reap_sweep,
    _take_fleet_snapshot,
    compute_api_worker_fleet_report,
    fleet_loop,
)
from charlie_work.fleet_registry import (
    _iter_registered_repo_contexts,
    _load_registry,
    count_fleet_runners,
    managed_repo_roots,
)
from charlie_work.registered_repos import parse_registry

BAD_KEY = "owner/bad"
GOOD_KEY = "owner/good"
SHAPES = ["not-an-entry", ["a", "b"], 7, None]
SHAPE_IDS = ["str", "list", "int", "null"]
REGISTRY_LOGGER = "charlie_work.fleet_registry"


def _write_fleet(fleet_dir: Path, repos: dict[str, Any]) -> Path:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    path = fleet_dir / "fleet.json"
    path.write_text(json.dumps({"version": 1, "repos": repos}), encoding="utf-8")
    return path


def _good_entry(tmp_path: Path) -> dict[str, Any]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "issues").mkdir(parents=True)
    config_path = repo / "orchestrator.config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "local_issues": {"enabled": True, "issues_dir": "docs/issues"},
                "dispatch": {"test_command": 'python -c "pass"'},
                "post_mortem": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    return {
        "repo_root": str(repo),
        "name_with_owner": GOOD_KEY,
        "config_path": str(config_path),
        "state_dir": str(state_dir),
        "first_seen": "2026-01-01T00:00:00Z",
        "last_seen": "2026-01-01T00:00:00Z",
    }


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Path:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    _write_fleet(fleet_dir, {BAD_KEY: request.param, GOOD_KEY: _good_entry(tmp_path)})
    return fleet_dir


def _skip_warnings(caplog: pytest.LogCaptureFixture, shape: object) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == REGISTRY_LOGGER
        and record.levelno == logging.WARNING
        and BAD_KEY in record.getMessage()
        and type(shape).__name__ in record.getMessage()
    ]


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
@pytest.mark.parametrize("explicit", [None, (BAD_KEY, GOOD_KEY)], ids=["all", "explicit"])
def test_select_repos_skips_non_mapping_entry_with_one_warning(
    fleet: Path, explicit: tuple[str, ...] | None, caplog: pytest.LogCaptureFixture
) -> None:
    registry = _load_registry(fleet / "fleet.json")
    shape = registry["repos"][BAD_KEY]

    with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
        selected = parse_registry(
            json.dumps(registry), path=Path("fleet.json"), fleet_dir_override=None
        ).select(explicit)

    assert [repo.key for repo in selected] == [GOOD_KEY]
    assert len(_skip_warnings(caplog, shape)) == 1


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_fleet_loop_runs_the_good_lane_beside_a_non_mapping_entry(fleet: Path) -> None:
    before = json.loads((fleet / "fleet.json").read_text(encoding="utf-8"))["repos"][BAD_KEY]

    result = fleet_loop(
        fleet_dir_override=str(fleet), global_config=None, work_only=True, dry_run=True
    )

    assert set(result.data["repos"]) == {GOOD_KEY}
    assert not result.data["repos"][GOOD_KEY].get("errored")
    after = json.loads((fleet / "fleet.json").read_text(encoding="utf-8"))["repos"]
    assert after[BAD_KEY] == before, "a read-side skip must not rewrite fleet.json"


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_reap_sweep_skips_non_mapping_entry(fleet: Path) -> None:
    results = _run_fleet_reap_sweep(fleet_dir_override=str(fleet), dry_run=True)

    assert set(results) == {GOOD_KEY}


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_live_count_walker_skips_non_mapping_entry(
    fleet: Path, caplog: pytest.LogCaptureFixture
) -> None:
    shape = _load_registry(fleet / "fleet.json")["repos"][BAD_KEY]
    skipped: list[str] = []

    with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
        contexts = list(_iter_registered_repo_contexts(str(fleet), skipped))

    assert [ctx[0] for ctx in contexts] == [GOOD_KEY]
    assert skipped == []
    assert len(_skip_warnings(caplog, shape)) == 1


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_count_fleet_runners_skips_non_mapping_entry(fleet: Path) -> None:
    total, busy, _skipped = count_fleet_runners(str(fleet))

    assert (total, busy) == (0, 0)


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_managed_repo_roots_skips_non_mapping_entry(fleet: Path) -> None:
    assert set(managed_repo_roots(str(fleet))) == {"good"}


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_fleet_snapshot_skips_non_mapping_entry(fleet: Path) -> None:
    snapshot = _take_fleet_snapshot(fleet_dir_override=str(fleet))

    assert {key for key, _snap in snapshot.repo_snapshots} == {GOOD_KEY}


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
def test_api_worker_fleet_report_skips_non_mapping_entry(fleet: Path) -> None:
    # The good repo configures no api worker, so the report is None once the
    # damaged entry is skipped instead of raising.
    assert compute_api_worker_fleet_report(fleet_dir_override=str(fleet)) is None


@pytest.mark.parametrize("shape", SHAPES, ids=SHAPE_IDS)
def test_allocation_prologue_skips_non_mapping_entry(tmp_path: Path, shape: object) -> None:
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, {BAD_KEY: shape})

    events = _run_fleet_allocation_prologue(
        str(fleet_dir),
        _allocation_config(enabled=True, managed_root="C:/actions-runners"),
        dry_run=True,
    )

    assert events == [
        {
            "repo_key": "fleet",
            "type": "runner_allocation_skipped",
            "reason": "no usable repo root in the fleet registry",
        }
    ]


@pytest.mark.parametrize("shape", SHAPES, ids=SHAPE_IDS)
def test_autoscale_prologue_skips_non_mapping_entry(
    tmp_path: Path, shape: object, caplog: pytest.LogCaptureFixture
) -> None:
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, {BAD_KEY: shape})
    global_config = OrchestratorConfig(
        runners=RunnersConfig(fleet_autoscale_prologue=True),
        runner_scaling=RunnerScalingConfig(enabled=True, managed_root=str(tmp_path)),
    )

    with caplog.at_level(logging.INFO):
        events = _run_fleet_autoscale_prologue(str(fleet_dir), global_config, False)

    assert events == []
    assert "no repo with runner_scaling enabled found" in caplog.text


@pytest.mark.parametrize("fleet", SHAPES, ids=SHAPE_IDS, indirect=True)
@pytest.mark.parametrize("fleet_command", ["status", "review-queue", "operator-queue"])
def test_read_only_commands_skip_non_mapping_entry(fleet: Path, fleet_command: str) -> None:
    result = _run(fleet_command, str(fleet))

    assert set(result.data["repos"]) == {GOOD_KEY}
