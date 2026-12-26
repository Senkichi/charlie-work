from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from charlie_work.paths import find_repo_root, runtime_paths


def test_runtime_paths_are_repo_relative(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path, ".var/charlie-work")

    assert paths.root == tmp_path / ".var" / "charlie-work"
    assert paths.state_file == paths.root / "state.json"


def test_runtime_paths_warns_on_phantom_state_dir(tmp_path: Path, caplog: Any) -> None:
    from charlie_work.paths import runtime_paths

    state_dir = tmp_path / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    (state_dir / "events.db").write_bytes(b"")
    (state_dir / "state.json.lock").write_text("", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        runtime_paths(tmp_path, ".var/charlie-work")

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(state_dir.resolve()) in warnings[0].message
    assert "state.json" in warnings[0].message


def test_runtime_paths_check_phantom_false_suppresses_warning(tmp_path: Path, caplog: Any) -> None:
    from charlie_work.paths import runtime_paths

    state_dir = tmp_path / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    (state_dir / "events.db").write_bytes(b"")
    (state_dir / "state.json.lock").write_text("", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        runtime_paths(tmp_path, ".var/charlie-work", check_phantom=False)

    assert not caplog.records


def test_supervisor_runtime_paths_suppresses_phantom_warning(
    tmp_path: Path, caplog: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import supervise

    monkeypatch.setattr(supervise, "_ORCHESTRATOR_ROOT", tmp_path)
    state_dir = tmp_path / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    (state_dir / "events.db").write_bytes(b"")
    (state_dir / "state.json.lock").write_text("", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        paths = supervise.supervisor_runtime_paths(".var/charlie-work")

    assert paths.root == state_dir.resolve()
    phantom_warnings = [r for r in caplog.records if "sibling artifacts" in r.message]
    assert not phantom_warnings


def test_runtime_paths_silent_without_sibling_artifacts(tmp_path: Path, caplog: Any) -> None:
    from charlie_work.paths import runtime_paths

    state_dir = tmp_path / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        runtime_paths(tmp_path, ".var/charlie-work")

    assert not caplog.records


def test_runtime_paths_no_warn_for_absolute_unrelated_state_dir(
    tmp_path: Path, caplog: Any
) -> None:
    from charlie_work.paths import runtime_paths

    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "some-file.txt").write_text("data", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        runtime_paths(tmp_path, str(unrelated))

    assert not caplog.records


def test_runtime_paths_silent_when_state_dir_absent(tmp_path: Path, caplog: Any) -> None:
    from charlie_work.paths import runtime_paths

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        runtime_paths(tmp_path, ".var/charlie-work")

    assert not caplog.records


def test_runtime_paths_silent_when_state_json_exists(tmp_path: Path, caplog: Any) -> None:
    from charlie_work.paths import runtime_paths

    state_dir = tmp_path / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_text("{}", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="charlie_work.paths"):
        runtime_paths(tmp_path, ".var/charlie-work")

    assert not caplog.records


def test_find_repo_root_explicit_marker_git_dir_returns_self(tmp_path: Path) -> None:
    marker_repo = tmp_path / "fake-repo"
    (marker_repo / ".git").mkdir(parents=True)

    assert find_repo_root(marker_repo, explicit=True) == marker_repo.resolve()
