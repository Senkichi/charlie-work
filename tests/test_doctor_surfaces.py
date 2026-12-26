from __future__ import annotations

from pathlib import Path
from charlie_work.config import (
    AutoMergeConfig,
    DevinConfig,
    WorkerRoleConfig,
)
from charlie_work.doctor import run_doctor
from charlie_work.instrumentation import log_event
from charlie_work.paths import runtime_paths
from charlie_work.subprocess_runner import RunResult
from _doctor_fixtures import (
    FakeDoctorGitHub,
    _config,
    _write_sidecar,
)


def test_check_recent_lane_failures_surfaces_past_event(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    log_event(
        paths.state_file,
        "fleet_pass_config_error",
        {
            "repo_key": "owner/repo",
            "error": "ConfigError: unknown key(s) in config section 'cross_family': auto_verdict",
        },
        repo="owner/repo",
    )

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["recent lane failures"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "cross_family" in check.detail
    assert ok is True


def test_check_recent_lane_failures_silent_when_no_events(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    assert "recent lane failures" not in by_name


def test_check_cross_repo_escalations_surfaces_found_in_repo(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    for issue_number, found_in_repo in (
        (101, "fleet_sibling"),
        (102, "fleet_sibling"),
        (103, "swole"),
    ):
        log_event(
            paths.state_file,
            "dispatch_cross_repo_escalated",
            {
                "issue_number": issue_number,
                "reason": (
                    "cross_repo_target: a referenced file path is absent from "
                    "the target repo but found under exactly one other "
                    f"managed fleet repo ({found_in_repo!r})"
                ),
                "neutral_paths": [],
                "missing_paths": ["src/some/file.py"],
                "found_in_repo": found_in_repo,
            },
        )

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["cross-repo escalations"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "3 dispatch_cross_repo_escalated event(s)" in check.detail
    assert "fleet_sibling (2)" in check.detail
    assert "swole (1)" in check.detail
    assert "unattributed" not in check.detail
    assert ok is True


def test_check_cross_repo_escalations_buckets_unattributed_by_reason(
    tmp_path: Path,
) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    log_event(
        paths.state_file,
        "dispatch_cross_repo_escalated",
        {
            "issue_number": 104,
            "reason": (
                "cross_repo_scope: issue title starts with 'other-repo': -- "
                "the issue's deliverables target other-repo"
            ),
            "neutral_paths": [],
            "missing_paths": [],
            "found_in_repo": None,
        },
    )
    log_event(
        paths.state_file,
        "dispatch_cross_repo_escalated",
        {
            "issue_number": 105,
            "reason": (
                "cross_repo_target: 'C:\\\\elsewhere\\\\foo.py' is an absolute "
                "path outside the target repo and exists on disk"
            ),
            "neutral_paths": [],
            "missing_paths": ["C:\\elsewhere\\foo.py"],
            "found_in_repo": None,
        },
    )

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    check = by_name["cross-repo escalations"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "2 dispatch_cross_repo_escalated event(s)" in check.detail
    assert "pointing at:" not in check.detail
    assert "cross_repo_scope (1)" in check.detail
    assert "cross_repo_target (1)" in check.detail
    assert ok is True


def test_check_cross_repo_escalations_silent_when_no_events(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {c.name: c for c in checks}
    assert "cross-repo escalations" not in by_name


def test_doctor_surfaces_in_progress_corroboration_alive_but_polling(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    import time
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    from charlie_work.config import PostMortemConfig, WatchdogConfig

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    old_time = datetime.now(UTC) - timedelta(minutes=30)
    fresh_time = datetime.now(UTC) - timedelta(minutes=1)

    def _plant_claude_worker(issue_number: int, *, fresh_corroboration: bool) -> None:
        log_path = sessions_dir / f"issue-{issue_number}.claude.log"
        log_path.write_text("working\n", encoding="utf-8")
        os.utime(log_path, (time.time(), old_time.timestamp()))

        events_path = sessions_dir / f"issue-{issue_number}.events.jsonl"
        ts = fresh_time if fresh_corroboration else old_time
        events_path.write_text(
            f'{{"type": "tool_call", "timestamp": "{ts.isoformat()}"}}\n',
            encoding="utf-8",
        )
        os.utime(events_path, (time.time(), ts.timestamp()))

        _write_sidecar(
            sessions_dir,
            f"issue-{issue_number}.claude.json",
            {
                "issue_number": issue_number,
                "branch": f"agent/issue-{issue_number}",
                "worktree_path": str(tmp_path / f"wt-{issue_number}"),
                "prompt_path": "p.md",
                "command": ["claude", "p.md"],
                "pid": 80000 + issue_number,
                "started_at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
                "log_path": str(log_path),
                "error": None,
                "failure_kind": None,
                "process_start_time": 1710000000.0,
                "reclaimed": None,
            },
        )

    _plant_claude_worker(1346, fresh_corroboration=True)
    _plant_claude_worker(1347, fresh_corroboration=False)

    monkeypatch.setattr(
        "charlie_work.devin_shell.probe_devin",
        lambda repo_root, **kwargs: RunResult(returncode=0, stdout="devin 1.2.3", stderr=""),
    )
    config = _config(
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
        devin=DevinConfig(sessions_dir="sessions"),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db")),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    with patch("charlie_work.worker_fate.is_alive", return_value=True):
        ok, checks = run_doctor(
            tmp_path, paths, config, tmp_path / "c.yaml", gh, adapter_probe=True
        )

    by_name = {c.name: c for c in checks}
    assert "in-progress worker corroboration" in by_name
    check = by_name["in-progress worker corroboration"]

    assert check.ok is False
    assert check.severity == "warning"
    assert "alive-but-polling (1)" in check.detail
    assert "issue #1346" in check.detail
    assert "fresh=True" in check.detail
    assert "stalled/dead (1)" in check.detail
    assert "issue #1347" in check.detail
    assert "fresh=False" in check.detail
    assert ok is True


def test_doctor_in_progress_corroboration_silent_when_no_workers(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "charlie_work.devin_shell.probe_devin",
        lambda repo_root, **kwargs: RunResult(returncode=0, stdout="devin 1.2.3", stderr=""),
    )
    config = _config(
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
        devin=DevinConfig(sessions_dir="sessions"),
        worker=WorkerRoleConfig(harness="devin-shell"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    (tmp_path / "sessions").mkdir()

    _, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh, adapter_probe=True)

    by_name = {c.name: c for c in checks}
    check = by_name["in-progress worker corroboration"]
    assert check.ok is True
    assert "no in-progress workers" in check.detail
