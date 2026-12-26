"""A blank recorded state_dir is derived from repo_root and config, never the cwd.

Covers ``fleet_registry._iter_registered_repo_contexts`` and its two consumers
that care: the fleet-wide Worker cap census and the main-sync pass.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from charlie_work import layout, live_session_count, main_sync
from charlie_work.fleet_registry import (
    _iter_registered_repo_contexts,
    count_fleet_live_sessions,
)
from charlie_work.main_sync import RepoSyncResult, run_main_sync_pass

BLANK_VALUES = ["", None, "__absent__"]


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _make_repo(tmp_path: Path, config_text: str = "") -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "orchestrator.config.yaml").write_text(config_text, encoding="utf-8")
    return repo


def _write_fleet(tmp_path: Path, repo: Path, state_value: object) -> Path:
    entry: dict[str, object] = {
        "repo_root": str(repo),
        "config_path": str(repo / "orchestrator.config.yaml"),
        "last_seen": _now(),
    }
    if state_value != "__absent__":
        entry["state_dir"] = state_value
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": {"owner/blank": entry}}), encoding="utf-8"
    )
    return fleet_dir


def _chdir_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The cwd holds a dispatches/sessions dir and a state.json, so a cwd
    # fallback would look like a healthy state dir.
    elsewhere = tmp_path / "elsewhere"
    layout.sessions_dir_default(elsewhere).mkdir(parents=True)
    layout.state_file_path(elsewhere).write_text("{}", encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    return elsewhere


@pytest.mark.parametrize("state_value", BLANK_VALUES)
def test_walker_derives_default_state_dir_from_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_value: object
) -> None:
    repo = _make_repo(tmp_path)
    derived = repo / layout.DEFAULT_STATE_DIR
    derived.mkdir(parents=True)
    fleet_dir = _write_fleet(tmp_path, repo, state_value)
    _chdir_elsewhere(tmp_path, monkeypatch)

    skipped: list[str] = []
    yielded = list(_iter_registered_repo_contexts(str(fleet_dir), skipped))

    assert skipped == []
    assert [(name, state_dir) for name, _root, state_dir, _cfg in yielded] == [
        ("owner/blank", derived.resolve())
    ]


@pytest.mark.parametrize("state_value", BLANK_VALUES)
def test_walker_derives_state_dir_from_configured_runtime_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_value: object
) -> None:
    repo = _make_repo(tmp_path, "runtime:\n  state_dir: custom-state\n")
    derived = repo / "custom-state"
    derived.mkdir()
    fleet_dir = _write_fleet(tmp_path, repo, state_value)
    _chdir_elsewhere(tmp_path, monkeypatch)

    skipped: list[str] = []
    yielded = list(_iter_registered_repo_contexts(str(fleet_dir), skipped))

    assert skipped == []
    assert [state_dir for _name, _root, state_dir, _cfg in yielded] == [derived.resolve()]


@pytest.mark.parametrize("state_value", BLANK_VALUES)
def test_walker_skips_and_reports_when_derived_state_dir_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_value: object
) -> None:
    repo = _make_repo(tmp_path)  # no .var/charlie-work under the repo
    fleet_dir = _write_fleet(tmp_path, repo, state_value)
    _chdir_elsewhere(tmp_path, monkeypatch)

    skipped: list[str] = []
    yielded = list(_iter_registered_repo_contexts(str(fleet_dir), skipped))

    assert yielded == []
    assert skipped == ["owner/blank"]


def test_worker_cap_census_reads_derived_state_file_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An explicit devin.sessions_dir resolves against repo_root, so the census
    # reaches its lock-free state.json read for this repo either way; the
    # question is which state.json it corroborates against.
    repo = _make_repo(tmp_path, "devin:\n  sessions_dir: sessions-here\n")
    (repo / "sessions-here").mkdir()
    derived = repo / layout.DEFAULT_STATE_DIR
    derived.mkdir(parents=True)
    layout.state_file_path(derived).write_text("{}", encoding="utf-8")
    fleet_dir = _write_fleet(tmp_path, repo, None)
    _chdir_elsewhere(tmp_path, monkeypatch)

    read_paths: list[Path] = []
    real_read = live_session_count.read_fleet_census_state

    def recording_read(state_file: Path, name: str) -> object:
        read_paths.append(Path(state_file))
        return real_read(state_file, name)

    monkeypatch.setattr(live_session_count, "read_fleet_census_state", recording_read)

    live, skipped = count_fleet_live_sessions(str(fleet_dir))

    assert (live, skipped) == (0, [])
    assert read_paths == [layout.state_file_path(derived.resolve())]


def test_main_sync_writes_through_derived_state_dir_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    derived = repo / layout.DEFAULT_STATE_DIR
    derived.mkdir(parents=True)
    fleet_dir = _write_fleet(tmp_path, repo, "")
    _chdir_elsewhere(tmp_path, monkeypatch)

    seen: list[Path] = []

    def fake_sync_repo(ctx: main_sync.SyncContext) -> RepoSyncResult:
        seen.append(ctx.write_gate.state_path)
        return RepoSyncResult(ctx.repo, "skipped", "up_to_date")

    monkeypatch.setattr(main_sync, "sync_repo", fake_sync_repo)

    result = run_main_sync_pass(
        fleet_dir_override=str(fleet_dir), exclude_root=tmp_path / "other", dry_run=True
    )

    assert result.skipped_repos == ()
    assert seen == [layout.state_file_path(derived.resolve())]
