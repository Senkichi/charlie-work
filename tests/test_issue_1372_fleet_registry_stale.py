from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import tempfile as _tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from _fleet_dispatch_fixtures import _make_fleet_json
from charlie_work.fleet_dispatch import (
    _parse_registry_timestamp,
    _prune_stale_registry_entries,
    fleet_loop,
)
from charlie_work.fleet_lanes import REAL_LANE_PORTS, open_lane
from charlie_work.fleet_registry import _load_registry, touch_repo
from charlie_work.github import GitHub
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths

_real_gettempdir = _tempfile.gettempdir


class _FakeGitHub(GitHub):
    def __init__(self, repo_root: Path, name: str = "owner/repo") -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "repo_root", repo_root)

    def name_with_owner(self) -> str:
        return self._name  # type: ignore[attr-defined]


def test_touch_repo_refuses_repo_root_under_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import fleet_registry

    monkeypatch.setattr(fleet_registry, "_get_temp_dir", _real_gettempdir)

    fleet_dir = tmp_path / "fleet"
    temp_root = Path(_real_gettempdir())
    repo_root = temp_root / "cw-1372-test-repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    try:
        paths = runtime_paths(repo_root, ".var/charlie-work")
        gh = _FakeGitHub(repo_root)

        registry = touch_repo(str(fleet_dir), repo_root, paths, gh)

        assert registry == {"version": 1, "repos": {}}
        assert not (fleet_dir / "fleet.json").exists()
    finally:
        import shutil

        shutil.rmtree(repo_root, ignore_errors=True)


def test_touch_repo_writes_for_repo_root_outside_temp_dir(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    paths = runtime_paths(repo_root, ".var/charlie-work")
    gh = _FakeGitHub(repo_root)

    registry = touch_repo(str(fleet_dir), repo_root, paths, gh)

    assert "owner/repo" in registry["repos"]
    assert registry["repos"]["owner/repo"]["repo_root"] == str(repo_root)
    assert (fleet_dir / "fleet.json").exists()


def test_autouse_fixture_isolates_fleet_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.fleet_paths import fleet_dir
    from charlie_work.safe_path import contains

    fleet_dir_env = os.environ.get("CHARLIE_WORK_FLEET_DIR")
    assert fleet_dir_env is not None, (
        "CHARLIE_WORK_FLEET_DIR must be set by the autouse _isolate_fleet_registry "
        "fixture — without it, tests write to the operator's live registry."
    )

    resolved = fleet_dir()
    assert resolved == Path(fleet_dir_env)
    assert contains(tmp_path, resolved), (
        f"fleet_dir() resolved to {resolved}, which escapes tmp_path={tmp_path} "
        "— the autouse fixture is not isolating the fleet registry."
    )

    with monkeypatch.context() as m:
        m.delenv("CHARLIE_WORK_FLEET_DIR", raising=False)
        platform_default = fleet_dir()
    assert platform_default != resolved
    assert not contains(tmp_path, platform_default), (
        f"fleet_dir() with CHARLIE_WORK_FLEET_DIR unset resolved to "
        f"{platform_default} under tmp_path — the platform-default fallback "
        "is broken, so this test cannot detect a missing fixture."
    )


def test_cli_main_leaves_real_fleet_registry_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _cli_fixtures import _FakeGitHub as _CliFakeGitHub
    from _cli_fixtures import _make_repo
    from charlie_work import cli, layout
    from charlie_work.safe_path import contains

    monkeypatch.setattr(cli, "GitHub", _CliFakeGitHub)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _make_repo(repo_root)
    summary = repo / "summary.md"
    summary.write_text("lgtm", encoding="utf-8")

    with monkeypatch.context() as m:
        m.delenv("CHARLIE_WORK_FLEET_DIR", raising=False)
        real_fleet_json = layout.fleet_registry_path()
    assert not contains(tmp_path, real_fleet_json)
    real_hash_before = (
        hashlib.sha256(real_fleet_json.read_bytes()).hexdigest()
        if real_fleet_json.exists()
        else None
    )

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "verdict",
            "--pr",
            "1",
            "--decision",
            "approved",
            "--summary-file",
            str(summary),
        ]
    )
    assert rc == 0

    isolated_fleet_json = layout.fleet_registry_path()
    assert contains(tmp_path, isolated_fleet_json)
    assert isolated_fleet_json.exists()
    data = json.loads(isolated_fleet_json.read_text(encoding="utf-8"))
    assert data["repos"]["owner/repo"]["repo_root"] == str(repo)

    if real_hash_before is None:
        assert not real_fleet_json.exists()
    else:
        real_hash_after = hashlib.sha256(real_fleet_json.read_bytes()).hexdigest()
        assert real_hash_after == real_hash_before, (
            f"real fleet registry {real_fleet_json} changed during cli.main "
            "(sha256 mismatch) — fleet-dir isolation is not holding."
        )


def _write_fleet_json(
    fleet_dir: Path,
    entries: dict[str, dict[str, str]],
) -> Path:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    fleet_json = fleet_dir / "fleet.json"
    registry = {"version": 1, "repos": entries}
    fleet_json.write_text(json.dumps(registry), encoding="utf-8")
    return fleet_json


def test_fleet_loop_stale_entry_skipped_and_warned_to_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    valid_repo = tmp_path / "valid-repo"
    valid_repo.mkdir()
    (valid_repo / ".git").mkdir()
    valid_state = valid_repo / ".var" / "charlie-work"
    valid_state.mkdir(parents=True)

    dead_repo_root = tmp_path / "dead-repo"
    dead_state_dir = tmp_path / "dead-state"

    now = datetime.now(UTC)
    entries = {
        "owner/valid": {
            "repo_root": str(valid_repo),
            "name_with_owner": "owner/valid",
            "config_path": str(valid_repo / "orchestrator.config.yaml"),
            "state_dir": str(valid_state),
            "first_seen": now.isoformat().replace("+00:00", "Z"),
            "last_seen": now.isoformat().replace("+00:00", "Z"),
        },
        "owner/dead": {
            "repo_root": str(dead_repo_root),
            "name_with_owner": "owner/dead",
            "config_path": str(dead_repo_root / "orchestrator.config.yaml"),
            "state_dir": str(dead_state_dir),
            "first_seen": now.isoformat().replace("+00:00", "Z"),
            "last_seen": now.isoformat().replace("+00:00", "Z"),
        },
    }
    _make_fleet_json(tmp_path, fleet_dir, entries)

    from charlie_work.config import OrchestratorConfig

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep",
        lambda *_args: [],
    )
    mock_a = MagicMock()
    mock_a.loop.return_value = MagicMock(ok=True, message="ok", data={})
    ports = dataclasses.replace(
        REAL_LANE_PORTS,
        load_layered_config=lambda *_args, **_kwargs: OrchestratorConfig(),
        GitHub=MagicMock(),
        OrchestratorApp=MagicMock(return_value=mock_a),
    )
    opener = functools.partial(
        open_lane,
        fleet_state_path=fleet_dir / "state.json",
        ports=ports,
    )

    result = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        work_only=False,
        lane_opener=opener,
    )

    assert result.ok is True
    assert result.data["repos"]["owner/dead"]["ok"] is True
    assert result.data["repos"]["owner/dead"].get("stale") is True
    assert "owner/dead" in result.data.get("stale", [])

    fleet_state_path = fleet_dir / "state.json"
    daemon_events = query_events(fleet_state_path, kind="fleet_registry_stale_entry")
    stale_detect_events = [
        e for e in daemon_events if e["payload"].get("reason") == "repo_root_missing"
    ]
    assert len(stale_detect_events) == 1
    assert stale_detect_events[0]["level"] == "warning"
    assert stale_detect_events[0]["payload"]["repo_key"] == "owner/dead"

    assert not dead_state_dir.exists(), (
        f"dead state_dir {dead_state_dir} must not be created — log_event "
        f"auto-mkdirs (#746) would resurrect a zombie directory."
    )


def test_run_fleet_status_stale_does_not_flip_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    valid_repo = tmp_path / "valid-repo"
    valid_repo.mkdir()
    (valid_repo / ".git").mkdir()
    valid_state = valid_repo / ".var" / "charlie-work"
    valid_state.mkdir(parents=True)

    dead_repo_root = tmp_path / "dead-repo"

    now = datetime.now(UTC)
    entries = {
        "owner/valid": {
            "repo_root": str(valid_repo),
            "name_with_owner": "owner/valid",
            "config_path": str(valid_repo / "orchestrator.config.yaml"),
            "state_dir": str(valid_state),
            "first_seen": now.isoformat().replace("+00:00", "Z"),
            "last_seen": now.isoformat().replace("+00:00", "Z"),
        },
        "owner/dead": {
            "repo_root": str(dead_repo_root),
            "name_with_owner": "owner/dead",
            "config_path": str(dead_repo_root / "orchestrator.config.yaml"),
            "state_dir": str(tmp_path / "dead-state"),
            "first_seen": now.isoformat().replace("+00:00", "Z"),
            "last_seen": now.isoformat().replace("+00:00", "Z"),
        },
    }
    _write_fleet_json(fleet_dir, entries)

    from charlie_work.cli import run_fleet_status

    with (
        patch("charlie_work.registered_repos.load_layered_config") as mock_cfg,
        patch("charlie_work.fleet_status.runtime_paths") as mock_paths,
        patch("charlie_work.fleet_status.GitHub") as mock_gh,
        patch("charlie_work.fleet_status.OrchestratorApp") as mock_app,
        patch("charlie_work.fleet_status.compute_api_worker_fleet_report") as mock_report,
    ):
        from charlie_work.config import OrchestratorConfig

        mock_cfg.return_value = OrchestratorConfig()
        mock_p = MagicMock()
        mock_p.root = valid_state
        mock_paths.return_value = mock_p
        mock_gh.return_value = MagicMock()
        mock_a = MagicMock()
        mock_a.status.return_value = MagicMock(data={"ready_issue_count": 0})
        mock_app.return_value = mock_a
        mock_report.return_value = None

        args = MagicMock()
        args.fleet_dir = None
        result = run_fleet_status(args)

    assert result.ok is True
    stale_keys = [s["repo_key"] for s in result.data.get("stale", [])]
    assert "owner/dead" in stale_keys
    assert "owner/dead" not in [e["repo_key"] for e in result.data.get("errors", [])]


def test_prune_stale_registry_entries_after_grace(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_json = fleet_dir / "fleet.json"

    now = datetime.now(UTC)
    old_ts = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    recent_ts = now.isoformat().replace("+00:00", "Z")

    entries = {
        "owner/old-stale": {
            "repo_root": str(tmp_path / "old-stale"),
            "state_dir": str(tmp_path / "old-state"),
            "last_seen": old_ts,
        },
        "owner/recent-stale": {
            "repo_root": str(tmp_path / "recent-stale"),
            "state_dir": str(tmp_path / "recent-state"),
            "last_seen": recent_ts,
        },
        "owner/valid": {
            "repo_root": str(tmp_path / "valid"),
            "state_dir": str(tmp_path / "valid-state"),
            "last_seen": recent_ts,
        },
    }
    _write_fleet_json(fleet_dir, entries)

    pruned = _prune_stale_registry_entries(
        fleet_json,
        stale_keys=["owner/old-stale", "owner/recent-stale"],
        grace_days=7,
        now=now,
    )

    assert pruned == ["owner/old-stale"]

    after = _load_registry(fleet_json)
    assert "owner/old-stale" not in after["repos"]
    assert "owner/recent-stale" in after["repos"]
    assert "owner/valid" in after["repos"]


def test_prune_stale_registry_entries_grace_zero_disables(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_json = fleet_dir / "fleet.json"

    now = datetime.now(UTC)
    old_ts = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")

    entries = {
        "owner/old": {
            "repo_root": str(tmp_path / "old"),
            "state_dir": str(tmp_path / "old-state"),
            "last_seen": old_ts,
        },
    }
    _write_fleet_json(fleet_dir, entries)

    pruned = _prune_stale_registry_entries(
        fleet_json,
        stale_keys=["owner/old"],
        grace_days=0,
        now=now,
    )

    assert pruned == []
    after = _load_registry(fleet_json)
    assert "owner/old" in after["repos"]


def test_prune_stale_registry_entries_no_stale_keys_is_noop(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_json = fleet_dir / "fleet.json"
    _write_fleet_json(fleet_dir, {"owner/x": {"repo_root": "/x", "last_seen": "x"}})

    pruned = _prune_stale_registry_entries(
        fleet_json, stale_keys=[], grace_days=7, now=datetime.now(UTC)
    )
    assert pruned == []


def test_parse_registry_timestamp_round_trip() -> None:
    ts = "2026-08-21T12:00:00Z"
    parsed = _parse_registry_timestamp(ts)
    assert parsed is not None
    assert parsed.tzinfo is not None
    assert parsed.year == 2026
    assert parsed.month == 8
    assert parsed.day == 21

    assert _parse_registry_timestamp(None) is None
    assert _parse_registry_timestamp("") is None
    assert _parse_registry_timestamp("not-a-date") is None


def test_fleet_loop_prunes_stale_after_grace_with_injectable_clock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    now = datetime.now(UTC)
    old_ts = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")

    dead_repo_root = tmp_path / "dead-repo"
    dead_state_dir = tmp_path / "dead-state"

    entries = {
        "owner/dead": {
            "repo_root": str(dead_repo_root),
            "name_with_owner": "owner/dead",
            "config_path": str(dead_repo_root / "orchestrator.config.yaml"),
            "state_dir": str(dead_state_dir),
            "first_seen": old_ts,
            "last_seen": old_ts,
        },
    }
    _write_fleet_json(fleet_dir, entries)

    from charlie_work.config import OrchestratorConfig, RuntimeConfig

    global_config = OrchestratorConfig(runtime=RuntimeConfig(fleet_registry_stale_grace_days=7))

    with (
        patch("charlie_work.fleet_dispatch._run_fleet_allocation_prologue") as mock_alloc,
        patch("charlie_work.fleet_dispatch._run_fleet_autoscale_prologue") as mock_auto,
    ):
        mock_alloc.return_value = []
        mock_auto.return_value = []

        result = fleet_loop(
            fleet_dir_override=str(fleet_dir),
            global_config=global_config,
            work_only=False,
            now=now,
        )

    assert result.ok is True
    assert "owner/dead" in result.data.get("pruned", [])

    after = _load_registry(fleet_dir / "fleet.json")
    assert "owner/dead" not in after["repos"]

    fleet_state_path = fleet_dir / "state.json"
    prune_events = [
        e
        for e in query_events(fleet_state_path, kind="fleet_registry_stale_entry")
        if e["payload"].get("reason") == "pruned_after_grace"
    ]
    assert len(prune_events) == 1
    assert prune_events[0]["payload"]["repo_key"] == "owner/dead"
    assert prune_events[0]["payload"]["grace_days"] == 7


def test_fleet_loop_does_not_prune_within_grace_period(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    now = datetime.now(UTC)
    recent_ts = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")

    dead_repo_root = tmp_path / "dead-repo"

    entries = {
        "owner/dead": {
            "repo_root": str(dead_repo_root),
            "name_with_owner": "owner/dead",
            "config_path": str(dead_repo_root / "orchestrator.config.yaml"),
            "state_dir": str(tmp_path / "dead-state"),
            "first_seen": recent_ts,
            "last_seen": recent_ts,
        },
    }
    _write_fleet_json(fleet_dir, entries)

    from charlie_work.config import OrchestratorConfig, RuntimeConfig

    global_config = OrchestratorConfig(runtime=RuntimeConfig(fleet_registry_stale_grace_days=7))

    with (
        patch("charlie_work.fleet_dispatch._run_fleet_allocation_prologue") as mock_alloc,
        patch("charlie_work.fleet_dispatch._run_fleet_autoscale_prologue") as mock_auto,
    ):
        mock_alloc.return_value = []
        mock_auto.return_value = []

        result = fleet_loop(
            fleet_dir_override=str(fleet_dir),
            global_config=global_config,
            work_only=False,
            now=now,
        )

    assert result.ok is True
    assert result.data.get("pruned", []) == []
    after = _load_registry(fleet_dir / "fleet.json")
    assert "owner/dead" in after["repos"]


def test_fleet_registry_stale_grace_days_default_is_7() -> None:
    from charlie_work.config import RuntimeConfig

    rc = RuntimeConfig()
    assert rc.fleet_registry_stale_grace_days == 7


def test_fleet_registry_stale_grace_days_accepts_zero() -> None:
    from charlie_work.config import RuntimeConfig

    rc = RuntimeConfig(fleet_registry_stale_grace_days=0)
    assert rc.fleet_registry_stale_grace_days == 0


def test_fleet_registry_stale_grace_days_rejects_negative() -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(
        ConfigError, match=r"^runtime\.fleet_registry_stale_grace_days: expected >= 0, got -1$"
    ):
        build_config_from_data({"runtime": {"fleet_registry_stale_grace_days": -1}})


def test_fleet_registry_stale_grace_days_rejects_bool() -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(
        ConfigError,
        match=r"^runtime\.fleet_registry_stale_grace_days: expected int, got True \(bool\)$",
    ):
        build_config_from_data({"runtime": {"fleet_registry_stale_grace_days": True}})


def test_fleet_registry_stale_grace_days_rejects_string() -> None:
    from charlie_work.config import ConfigError, build_config_from_data

    with pytest.raises(
        ConfigError,
        match=r"^runtime\.fleet_registry_stale_grace_days: expected int, got '7' \(str\)$",
    ):
        build_config_from_data({"runtime": {"fleet_registry_stale_grace_days": "7"}})


def test_fleet_registry_stale_grace_days_parses_from_yaml(
    tmp_path: Path,
) -> None:
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "orchestrator.config.yaml").write_text(
        "runtime:\n  state_dir: .var/charlie-work\n  fleet_registry_stale_grace_days: 14\n",
        encoding="utf-8",
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(tmp_path / "fleet"))
    assert config.runtime.fleet_registry_stale_grace_days == 14


def test_fleet_registry_stale_entry_classified_as_warning(
    tmp_path: Path,
) -> None:
    from charlie_work.instrumentation import log_event

    state_path = tmp_path / "state.json"
    log_event(
        state_path,
        "fleet_registry_stale_entry",
        {"repo_key": "owner/dead", "reason": "repo_root_missing"},
        repo="owner/dead",
    )

    recorded = query_events(state_path, kind="fleet_registry_stale_entry")
    assert len(recorded) == 1
    assert recorded[0]["level"] == "warning"
