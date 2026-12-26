from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _fleet_dispatch_fixtures import (
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.fleet_dispatch import fleet_loop


def _write_health_baseline(fleet_dir: Path, issues: dict[str, str]) -> Path:
    from charlie_work.fleet_dispatch import _fleet_health_state_path

    health_state = _fleet_health_state_path(str(fleet_dir))
    health_state.write_text(json.dumps({"version": 1, "issues": issues}), encoding="utf-8")
    return health_state


def _load_health_baseline(health_state: Path) -> dict[str, str]:
    from charlie_work.fleet_dispatch import _load_fleet_health_state

    return _load_fleet_health_state(health_state)


@pytest.mark.parametrize("registry_state", ["missing", "corrupt", "empty"])
def test_fleet_loop_unreadable_or_empty_registry_preserves_health_baseline(
    registry_state: str,
    tmp_path: Path,
) -> None:
    from charlie_work.config import NotifyConfig

    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    if registry_state == "corrupt":
        (fleet_dir / "fleet.json").write_text("{not valid json", encoding="utf-8")
    elif registry_state == "empty":
        (fleet_dir / "fleet.json").write_text(
            json.dumps({"version": 1, "repos": {}}), encoding="utf-8"
        )

    baseline = {
        "owner/ghost:-1": "ERROR",
        "owner/missing:9": "ERROR",
        "self-deploy:-1": "OK",
    }
    health_state = _write_health_baseline(fleet_dir, baseline)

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
    )

    assert _load_health_baseline(health_state) == baseline


def test_fleet_loop_gc_drops_baseline_key_for_repo_pruned_this_pass(
    tmp_path: Path,
) -> None:
    from charlie_work.config import NotifyConfig, RuntimeConfig

    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    now = datetime.now(UTC)
    old_ts = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    recent_ts = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")

    fleet_json = {
        "version": 1,
        "repos": {
            "owner/dead": {
                "repo_root": str(tmp_path / "dead"),
                "name_with_owner": "owner/dead",
                "config_path": str(tmp_path / "dead" / "orchestrator.config.yaml"),
                "state_dir": str(tmp_path / "dead-state"),
                "first_seen": old_ts,
                "last_seen": old_ts,
            },
            "owner/missing": {
                "repo_root": str(tmp_path / "missing"),
                "name_with_owner": "owner/missing",
                "config_path": str(tmp_path / "missing" / "orchestrator.config.yaml"),
                "state_dir": str(tmp_path / "missing-state"),
                "first_seen": recent_ts,
                "last_seen": recent_ts,
            },
        },
    }
    (fleet_dir / "fleet.json").write_text(json.dumps(fleet_json), encoding="utf-8")

    baseline = {
        "owner/dead:3": "ERROR",
        "owner/ghost:-1": "ERROR",
        "owner/missing:9": "ERROR",
        "self-deploy:-1": "OK",
    }
    health_state = _write_health_baseline(fleet_dir, baseline)

    global_config = OrchestratorConfig(
        runtime=RuntimeConfig(fleet_registry_stale_grace_days=7),
        notify=NotifyConfig(
            enabled=True,
            sink="file",
            file_path=str(tmp_path / "digest.jsonl"),
        ),
    )

    fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=global_config,
        repos=None,
        limit=1,
        merge=False,
        dry_run=False,
        work_only=False,
        now=now,
    )

    assert _load_health_baseline(health_state) == {
        "owner/missing:9": "ERROR",
        "self-deploy:-1": "OK",
    }
