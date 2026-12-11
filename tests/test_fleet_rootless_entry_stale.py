"""Issue #3348: a fleet registry entry with no recorded repo_root is stale, never the cwd.

``Path("")`` resolves to the process working directory, which always passes
``is_dir()`` — so ``entry.get("repo_root") or ""`` turned a damaged entry
(absent, null, or blank ``repo_root``) into a full Lane against whatever
checkout the ``fleet supervise`` process was started in. These tests pin the
new contract: the entry joins the issue-#1372 stale path (skipped, reported,
pruned after grace) in ``fleet_loop``, ``fleet status``, and the heartbeat's
``load_repos``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _fleet_registry_fixtures import _run
from _heartbeat_check_fixtures import _load_heartbeat_check
from charlie_work.config import OrchestratorConfig, RuntimeConfig
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.fleet_registry import _load_registry
from charlie_work.instrumentation import query_events

_ROOTLESS_VALUES = [None, "", "__absent__"]


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


def _rootless_entry(root_value: object) -> dict[str, object]:
    entry: dict[str, object] = {"name_with_owner": "owner/rootless"}
    if root_value != "__absent__":
        entry["repo_root"] = root_value
    return entry


def _supervisor_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cwd_repo = tmp_path / "supervisor-cwd"
    (cwd_repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(cwd_repo)
    return cwd_repo


@contextmanager
def _lane_stack(cwd_repo: Path) -> Iterator[MagicMock]:
    with (
        patch("charlie_work.fleet_dispatch.load_layered_config") as mock_cfg,
        patch("charlie_work.fleet_dispatch.runtime_paths") as mock_paths,
        patch("charlie_work.fleet_dispatch.GitHub") as mock_gh,
        patch("charlie_work.fleet_dispatch.OrchestratorApp") as mock_app,
        patch("charlie_work.fleet_dispatch._run_fleet_allocation_prologue", return_value=[]),
        patch("charlie_work.fleet_dispatch._run_fleet_autoscale_prologue", return_value=[]),
    ):
        mock_cfg.return_value = OrchestratorConfig()
        mock_p = MagicMock()
        mock_p.root = cwd_repo / ".var" / "charlie-work"
        mock_paths.return_value = mock_p
        mock_gh.return_value = MagicMock()
        mock_a = MagicMock()
        mock_a.loop.return_value = MagicMock(ok=True, message="ok", data={})
        mock_app.return_value = mock_a
        yield mock_app


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_fleet_loop_treats_rootless_entry_as_stale_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    cwd_repo = _supervisor_cwd(tmp_path, monkeypatch)
    _write_fleet(fleet_dir, {"owner/rootless": _rootless_entry(root_value)})

    with _lane_stack(cwd_repo) as mock_app:
        result = fleet_loop(fleet_dir_override=str(fleet_dir), global_config=None, work_only=False)

    assert mock_app.call_count == 0
    assert result.ok is True
    assert result.data["repos"]["owner/rootless"].get("stale") is True
    assert "owner/rootless" in result.data.get("stale", [])
    stale_events = [
        e
        for e in query_events(fleet_dir / "state.json", kind="fleet_registry_stale_entry")
        if e["payload"]["repo_key"] == "owner/rootless"
    ]
    assert [e["payload"]["reason"] for e in stale_events] == ["repo_root_unrecorded"]
    assert [e["payload"]["repo_root"] for e in stale_events] == [""]


def test_fleet_loop_prunes_dated_rootless_entry_after_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    cwd_repo = _supervisor_cwd(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    dated = _rootless_entry(None)
    dated["last_seen"] = _iso(now - timedelta(days=10))
    undated = {"name_with_owner": "owner/undated", "repo_root": ""}
    _write_fleet(fleet_dir, {"owner/rootless": dated, "owner/undated": undated})
    global_config = OrchestratorConfig(runtime=RuntimeConfig(fleet_registry_stale_grace_days=7))

    with _lane_stack(cwd_repo) as mock_app:
        result = fleet_loop(
            fleet_dir_override=str(fleet_dir),
            global_config=global_config,
            work_only=False,
            now=now,
        )

    assert mock_app.call_count == 0
    assert result.data.get("pruned", []) == ["owner/rootless"]
    remaining = _load_registry(fleet_dir / "fleet.json")["repos"]
    assert list(remaining) == ["owner/undated"]


@pytest.mark.parametrize("root_value", _ROOTLESS_VALUES)
def test_fleet_status_reports_rootless_entry_as_stale_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    entry = _rootless_entry(root_value)
    entry["last_seen"] = _iso(datetime.now(UTC))
    _write_fleet(fleet_dir, {"owner/rootless": entry})

    result = _run("status", str(fleet_dir))

    assert "owner/rootless" not in result.data["repos"]
    assert result.data["stale"] == [{"repo_key": "owner/rootless", "repo_root": ""}]


@pytest.mark.parametrize("root_value", [None, ""])
def test_heartbeat_load_repos_skips_rootless_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    hb = _load_heartbeat_check()
    fleet_dir = tmp_path / "fleet"
    _supervisor_cwd(tmp_path, monkeypatch)
    live_root = tmp_path / "live"
    live_root.mkdir()
    entries = {
        "owner/rootless": {"repo_root": root_value, "state_dir": str(tmp_path / "s1")},
        "owner/live": {"repo_root": str(live_root), "state_dir": str(tmp_path / "s2")},
    }
    _write_fleet(fleet_dir, entries)
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    repos, error = hb.load_repos()

    assert error is None
    assert [r.slug for r in repos] == ["owner/live"]
