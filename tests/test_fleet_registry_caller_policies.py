"""Patch-free characterization of caller policies for damaged fleet registry entries.

The live-count walker's retired exclusion is intentionally absent here; it is
already pinned by
``tests/test_fleet_repo_retirement.py::test_non_quiescent_retired_repo_is_excluded_from_fleet_caps``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _make_fleet_json,
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _local_lane_fixtures import _init_repo
from charlie_work.command_result import CommandResult
from charlie_work.fleet_dispatch import _take_fleet_snapshot, fleet_loop
from charlie_work.fleet_lanes import _run_fleet_reap_sweep
from charlie_work.instrumentation import query_events

# The stale-entry arrangement pins this input verbatim; pruning is disabled in
# these calls, so no date-window filter compares it against the real clock.
_STALE_LAST_SEEN = "2026-01-01T00:00:00Z"


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_local_issues_config(repo: Path, *, retired: bool = False) -> Path:
    path = repo / "orchestrator.config.yaml"
    lines: list[str] = []
    if retired:
        lines.append("fleet: {retired: true}")
    lines.extend(("local_issues:", "  enabled: true", "  issues_dir: docs/issues"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_local_repo(
    tmp_path: Path, name: str, *, retired: bool = False
) -> tuple[Path, Path, Path]:
    repo = tmp_path / name
    _init_repo(repo)
    (repo / "docs" / "issues").mkdir(parents=True)
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    config_path = _write_local_issues_config(repo, retired=retired)
    return repo, config_path, state_dir


def _registry_entry(
    key: str,
    repo_root: Path,
    config_path: Path,
    state_dir: Path,
    *,
    include_root: bool = True,
    last_seen: str | None = None,
) -> dict[str, Any]:
    stamp = last_seen or _now_iso()
    entry: dict[str, Any] = {
        "name_with_owner": key,
        "config_path": str(config_path),
        "state_dir": str(state_dir),
        "first_seen": stamp,
        "last_seen": stamp,
    }
    if include_root:
        entry["repo_root"] = str(repo_root)
    return entry


def _local_repo_entry(key: str, repo_parts: tuple[Path, Path, Path]) -> dict[str, Any]:
    repo, config_path, state_dir = repo_parts
    return _registry_entry(key, repo, config_path, state_dir)


def _assert_stale_fleet_loop_result(
    result: CommandResult,
    fleet_dir: Path,
    *,
    key: str,
    message: str,
    repo_root: str,
    reason: str,
) -> None:
    assert result.ok is True
    repo_result = result.data["repos"][key]
    assert repo_result["stale"] is True
    assert repo_result["pass_skipped"] is True
    assert repo_result["message"] == message
    assert result.data["stale"] == [key]
    assert result.data["pruned"] == []

    events = query_events(fleet_dir / "state.json", kind="fleet_registry_stale_entry")
    assert len(events) == 1
    assert events[0]["level"] == "warning"
    assert events[0]["payload"] == {
        "repo_key": key,
        "repo_root": repo_root,
        "reason": reason,
    }


def test_fleet_loop_reports_a_missing_root_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    root = tmp_path / "dead"
    key = "owner/stale"
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            key: _registry_entry(
                key,
                root,
                root / "orchestrator.config.yaml",
                root / ".var" / "charlie-work",
                last_seen=_STALE_LAST_SEEN,
            )
        },
    )

    result = fleet_loop(fleet_dir_override=str(fleet_dir), global_config=None, work_only=False)

    _assert_stale_fleet_loop_result(
        result,
        fleet_dir,
        key=key,
        message=f"repo_root missing, stale entry skipped: {root}",
        repo_root=str(root),
        reason="repo_root_missing",
    )
    assert not root.exists()
    registry = json.loads((fleet_dir / "fleet.json").read_text(encoding="utf-8"))
    assert registry["repos"][key]["last_seen"] == _STALE_LAST_SEEN


def test_fleet_loop_reports_an_unrecorded_root_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    root = tmp_path / "dead"
    key = "owner/stale"
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            key: _registry_entry(
                key,
                root,
                root / "orchestrator.config.yaml",
                root / ".var" / "charlie-work",
                include_root=False,
                last_seen=_STALE_LAST_SEEN,
            )
        },
    )

    result = fleet_loop(fleet_dir_override=str(fleet_dir), global_config=None, work_only=False)

    _assert_stale_fleet_loop_result(
        result,
        fleet_dir,
        key=key,
        message=f"repo_root not recorded, stale entry skipped: {key}",
        repo_root="",
        reason="repo_root_unrecorded",
    )
    assert not root.exists()
    registry = json.loads((fleet_dir / "fleet.json").read_text(encoding="utf-8"))
    assert registry["repos"][key]["last_seen"] == _STALE_LAST_SEEN


def test_reap_sweep_skips_stale_and_retired_entries_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    active = _make_local_repo(tmp_path, "active")
    retired = _make_local_repo(tmp_path, "retired", retired=True)
    stale_root = tmp_path / "dead"
    rootless_root = tmp_path / "rootless"
    repos = {
        "owner/active": _local_repo_entry("owner/active", active),
        "owner/retired": _local_repo_entry("owner/retired", retired),
        "owner/stale": _registry_entry(
            "owner/stale",
            stale_root,
            stale_root / "orchestrator.config.yaml",
            stale_root / ".var" / "charlie-work",
        ),
        "owner/rootless": _registry_entry(
            "owner/rootless",
            rootless_root,
            rootless_root / "orchestrator.config.yaml",
            rootless_root / ".var" / "charlie-work",
            include_root=False,
        ),
    }
    _make_fleet_json(tmp_path, fleet_dir, repos)

    result = _run_fleet_reap_sweep(fleet_dir_override=str(fleet_dir), dry_run=True)

    assert sorted(result) == ["owner/active"]
    events = query_events(fleet_dir / "state.json", kind="fleet_reap_sweep")
    assert sorted(event["payload"]["repo_key"] for event in events) == ["owner/active"]


def test_reap_sweep_config_error_preserves_type_and_does_not_starve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    bad = _make_local_repo(tmp_path, "bad")
    good = _make_local_repo(tmp_path, "good")
    bad[1].write_text("nonexistent_key: 1\n", encoding="utf-8")
    _make_fleet_json(
        tmp_path,
        fleet_dir,
        {
            "owner/bad": _local_repo_entry("owner/bad", bad),
            "owner/good": _local_repo_entry("owner/good", good),
        },
    )

    result = _run_fleet_reap_sweep(
        fleet_dir_override=str(fleet_dir),
        repos=("owner/bad", "owner/good"),
        dry_run=True,
    )

    assert set(result) == {"owner/bad", "owner/good"}
    bad_error = result["owner/bad"]["error"]
    assert bad_error.startswith("FieldError:")
    assert "nonexistent_key" in bad_error
    assert not bad_error.startswith("TypeError:")
    assert result["owner/good"]["dry_run"] is True

    events = query_events(fleet_dir / "state.json", kind="fleet_reap_sweep")
    assert len(events) == 2
    by_repo = {event["payload"]["repo_key"]: event for event in events}
    assert set(by_repo) == {"owner/bad", "owner/good"}
    assert by_repo["owner/bad"]["level"] == "warning"
    assert by_repo["owner/bad"]["payload"]["error"] == bad_error
    assert by_repo["owner/good"]["level"] == "info"
    assert "error" not in by_repo["owner/good"]["payload"]


def test_fleet_snapshot_keeps_a_repo_whose_config_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    bad_yaml = _make_local_repo(tmp_path, "bad-yaml")
    bad_key = _make_local_repo(tmp_path, "bad-key")
    ok = _make_local_repo(tmp_path, "ok")
    bad_yaml[1].write_text("local_issues: [unclosed", encoding="utf-8")
    bad_key[1].write_text("nonexistent_key: 1", encoding="utf-8")
    repos = {
        "owner/bad-yaml": _local_repo_entry("owner/bad-yaml", bad_yaml),
        "owner/bad-key": _local_repo_entry("owner/bad-key", bad_key),
        "owner/ok": _local_repo_entry("owner/ok", ok),
    }
    _make_fleet_json(tmp_path, fleet_dir, repos)

    snapshot = _take_fleet_snapshot(fleet_dir_override=str(fleet_dir))

    assert {key for key, _snap in snapshot.repo_snapshots} == {
        "owner/bad-yaml",
        "owner/bad-key",
        "owner/ok",
    }
