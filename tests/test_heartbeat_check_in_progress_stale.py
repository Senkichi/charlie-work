from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import (
    _iso,
    _load_heartbeat_check,
    _make_repo,
)


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


def test_check_in_progress_staleness_anomaly_when_unchanged_across_beats(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    updated = _iso(5)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    report = hb.Report()
    hb.check_in_progress_staleness(report, repo, [(99, updated)], prev, new, skip_delta=False)
    assert report.anomaly
    assert "99" in report.lines[0]


_BRANCH_99 = "agent/issue-99-some-fix-title-here"


def _set_file_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _write_state_issues(repo: Any, issues: dict[str, Any]) -> None:
    state_json = repo.state_dir / "state.json"
    state_json.parent.mkdir(parents=True, exist_ok=True)
    state_json.write_text(json.dumps({"issues": issues}), encoding="utf-8")


def _make_worktree_with_file(
    hb: ModuleType, repo: Any, branch: str, file_age_min: float, now: datetime
) -> Path:
    wt = hb._worktree_path_for_branch(repo, branch)
    wt.mkdir(parents=True, exist_ok=True)
    src = wt / "src"
    src.mkdir(exist_ok=True)
    f = src / "main.py"
    f.write_text("# worker activity\n", encoding="utf-8")
    _set_file_mtime(f, now - timedelta(minutes=file_age_min))
    return wt


def test_in_progress_stale_ok_when_worktree_fresh(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    _write_state_issues(repo, {"99": {"branch_name": _BRANCH_99}})
    _make_worktree_with_file(hb, repo, _BRANCH_99, file_age_min=5, now=now)
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated)], prev, new, skip_delta=False, now=now
    )
    assert not report.anomaly
    line = report.lines[0]
    assert line.startswith("OK ")
    assert "worktree-fresh=1" in line
    assert "worktree mtime" in line
    assert "99" in line


def test_in_progress_stale_anomaly_when_worktree_stale(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    _write_state_issues(repo, {"99": {"branch_name": _BRANCH_99}})
    _make_worktree_with_file(hb, repo, _BRANCH_99, file_age_min=60, now=now)
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated)], prev, new, skip_delta=False, now=now
    )
    assert report.anomaly
    line = report.lines[0]
    assert line.startswith("ANOMALY ")
    assert "no events across 2 beats" in line
    assert "worktree idle" in line
    assert "99" in line


def test_in_progress_stale_anomaly_when_worktree_missing(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    _write_state_issues(repo, {"99": {"branch_name": _BRANCH_99}})
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated)], prev, new, skip_delta=False, now=now
    )
    assert report.anomaly
    line = report.lines[0]
    assert line.startswith("ANOMALY ")
    assert "no worktree found" in line
    assert "99" in line


def test_in_progress_stale_ok_mixed_fresh_and_stale(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated, "100": updated}}
    new: dict[str, Any] = {}
    branch_100 = "agent/issue-100-another-fix-title"
    _write_state_issues(
        repo,
        {"99": {"branch_name": _BRANCH_99}, "100": {"branch_name": branch_100}},
    )
    _make_worktree_with_file(hb, repo, _BRANCH_99, file_age_min=5, now=now)
    _make_worktree_with_file(hb, repo, branch_100, file_age_min=60, now=now)
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated), (100, updated)], prev, new, skip_delta=False, now=now
    )
    assert report.anomaly
    line = report.lines[0]
    assert "#100" in line
    assert "worktree idle" in line
    assert "#99" not in line


def test_in_progress_stale_excludes_git_dir(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    _write_state_issues(repo, {"99": {"branch_name": _BRANCH_99}})
    wt = _make_worktree_with_file(hb, repo, _BRANCH_99, file_age_min=60, now=now)
    git_dir = wt / ".git"
    git_dir.mkdir(exist_ok=True)
    fresh_git_file = git_dir / "HEAD"
    fresh_git_file.write_text("ref: refs/heads/main\n", encoding="utf-8")
    _set_file_mtime(fresh_git_file, now - timedelta(minutes=1))
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated)], prev, new, skip_delta=False, now=now
    )
    assert report.anomaly
    assert "worktree idle" in report.lines[0]


def _make_junction(junction: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target.resolve())],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


_windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="junctions are a Windows reparse-point type"
)


@_windows_only
def test_in_progress_stale_excludes_junction_mtime(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    _write_state_issues(repo, {"99": {"branch_name": _BRANCH_99}})
    wt = _make_worktree_with_file(hb, repo, _BRANCH_99, file_age_min=60, now=now)
    shared_venv = tmp_path / "shared-venv"
    shared_venv.mkdir()
    fresh_venv_file = shared_venv / "pyvenv.cfg"
    fresh_venv_file.write_text("home = shared\n", encoding="utf-8")
    _set_file_mtime(fresh_venv_file, now - timedelta(minutes=1))
    _make_junction(wt / ".venv", shared_venv)
    assert not os.path.islink(wt / ".venv")
    assert os.path.isdir(wt / ".venv")
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated)], prev, new, skip_delta=False, now=now
    )
    assert report.anomaly
    assert "worktree idle" in report.lines[0]


def test_in_progress_stale_honors_worktrees_dir_override(hb: ModuleType, tmp_path: Path) -> None:
    repo = _make_repo(hb, tmp_path)
    now = datetime.now(timezone.utc)
    updated = _iso(5, base=now)
    prev = {"in_progress": {"99": updated}}
    new: dict[str, Any] = {}
    _write_state_issues(repo, {"99": {"branch_name": _BRANCH_99}})
    override_root = tmp_path / "custom-worktrees"
    repo.config_path.write_text(
        "claude_code:\n  worktrees_dir: custom-worktrees\n", encoding="utf-8"
    )
    wt = hb._worktree_path_for_branch(repo, _BRANCH_99, worktrees_dir=override_root)
    wt.mkdir(parents=True, exist_ok=True)
    src = wt / "src"
    src.mkdir(exist_ok=True)
    f = src / "main.py"
    f.write_text("# worker activity\n", encoding="utf-8")
    _set_file_mtime(f, now - timedelta(minutes=5))
    default_wt = repo.state_dir / "worktrees" / hb._slugify_branch(_BRANCH_99)
    assert not default_wt.exists()
    report = hb.Report()
    hb.check_in_progress_staleness(
        report, repo, [(99, updated)], prev, new, skip_delta=False, now=now
    )
    assert not report.anomaly
    line = report.lines[0]
    assert line.startswith("OK ")
    assert "worktree-fresh=1" in line
