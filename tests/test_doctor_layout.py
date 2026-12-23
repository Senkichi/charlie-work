from __future__ import annotations

from pathlib import Path
from charlie_work.config import (
    AutoMergeConfig,
    ClaudeCodeConfig,
    RuntimeConfig,
)
from charlie_work.doctor import run_doctor
from charlie_work.paths import runtime_paths
from _doctor_fixtures import (
    FakeDoctorGitHub,
    _config,
)


def test_doctor_state_dir_split_brain_silent_without_override(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    assert [c for c in checks if c.name == "state dir split-brain"] == []


def test_doctor_state_dir_split_brain_silent_when_explicit_state_dir_matches_default(
    tmp_path: Path,
) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir=".var/charlie-work"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    assert [c for c in checks if c.name == "state dir split-brain"] == []
    by_name = {c.name: c for c in checks}
    assert by_name["worktrees root"].ok is True


def test_doctor_state_dir_split_brain_silent_when_overridden_with_no_residue(
    tmp_path: Path,
) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir="custom-state"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    assert [c for c in checks if c.name == "state dir split-brain"] == []


def test_doctor_state_dir_split_brain_fires_on_residue(tmp_path: Path) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir="custom-state"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    default_root = tmp_path / ".var" / "charlie-work"
    (default_root / "worktrees" / "some-branch").mkdir(parents=True)
    (default_root / "state.json").write_text("{}", encoding="utf-8")
    (default_root / "events.db").write_bytes(b"\x00" * 32)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["state dir split-brain"]
    assert check.ok is False
    assert check.severity == "warning"
    assert str(default_root) in check.detail
    assert str(paths.root) in check.detail
    assert "state.json" in check.detail
    assert "worktrees" in check.detail
    assert "events.db" in check.detail


def test_doctor_state_dir_split_brain_fires_on_worktrees_only_production_shape(
    tmp_path: Path,
) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir="custom-state"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    default_root = tmp_path / ".var" / "charlie-work"
    (default_root / "worktrees" / "some-branch").mkdir(parents=True)
    (default_root / "worktrees" / "other-branch").mkdir(parents=True)
    (default_root / "events.db").write_bytes(b"")

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["state dir split-brain"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "worktrees" in check.detail
    assert "2 entries" in check.detail
    assert "state.json" not in check.detail
    assert "events.db" not in check.detail


def test_doctor_state_dir_split_brain_ignores_zero_byte_events_db(tmp_path: Path) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir="custom-state"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    default_root = tmp_path / ".var" / "charlie-work"
    default_root.mkdir(parents=True)
    (default_root / "events.db").write_bytes(b"")

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    assert [c for c in checks if c.name == "state dir split-brain"] == []


def test_doctor_worktrees_root_agrees_by_default(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["worktrees root"]
    assert check.ok is True
    assert check.severity == "error"
    assert str(paths.root / "worktrees") in check.detail


def test_doctor_worktrees_root_no_longer_diverges_when_state_dir_overridden(
    tmp_path: Path,
) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir="custom-state"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["worktrees root"]
    assert check.ok is True
    assert check.severity == "error"
    assert str(paths.root / "worktrees") in check.detail
    stale_default_worktrees = tmp_path / ".var" / "charlie-work" / "worktrees"
    assert str(stale_default_worktrees) not in check.detail


def test_doctor_worktrees_root_agrees_when_explicit_worktrees_dir_matches_state_dir(
    tmp_path: Path,
) -> None:
    config = _config(
        runtime=RuntimeConfig(state_dir="custom-state"),
        claude_code=ClaudeCodeConfig(worktrees_dir="custom-state/worktrees"),
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    assert by_name["worktrees root"].ok is True
