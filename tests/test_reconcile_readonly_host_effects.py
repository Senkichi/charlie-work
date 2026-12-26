from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from _api_budget_fixtures import api_worker_config, write_api_sidecar
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _reconcile_fixtures import FakeGitHub, _issue, _pr
from _sessions_db_fixtures import make_sessions_db
from charlie_work.config import OrchestratorConfig, PostMortemConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.workflow import OrchestratorApp


def _launch_stalled_app(
    tmp_path: Path, *, dry_run: bool, unrelated_merged_pr_drift: bool = False
) -> tuple[OrchestratorApp, FakeGitHub, Path]:
    """An app whose sessions directory holds one live Devin Worker frozen at
    the shim marker for 20 minutes (past the launch-stall grace)."""
    worktree_path = "/tmp/worktree-55"
    now = datetime.now(UTC)
    db_path = tmp_path / "sessions.db"
    make_sessions_db(
        db_path,
        session_id="sess-55",
        working_directory=worktree_path,
        created_at=now.isoformat(),
        rows=[
            {
                "role": "assistant",
                "content": "still working",
                "created_at": (now - timedelta(minutes=20)).isoformat(),
            }
        ],
    )
    config = OrchestratorConfig(post_mortem=PostMortemConfig(db_path=str(db_path)))
    prs = []
    issues = [_issue(55, [config.labels.in_progress])]
    if unrelated_merged_pr_drift:
        prs = [_pr(456, "MERGED", head_ref="agent/issue-123-x")]
        issues.append(_issue(123, [config.labels.in_progress]))
    gh = FakeGitHub(prs=prs, issues=issues)

    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-55.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")
    old_time = now - timedelta(minutes=20)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))
    sidecar_path = devin_sidecar_path(sessions_dir, 55)
    record = SessionRecord(
        issue_number=55,
        branch="agent/issue-55",
        worktree_path=worktree_path,
        prompt_path="/tmp/prompt-55.md",
        command=("devin", "prompt.md"),
        pid=99999,
        started_at=old_time.isoformat(),
        log_path=str(log_path),
        error=None,
        process_start_time=old_time.timestamp(),
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)
    return app, gh, sidecar_path


def _run_with_fake_kill(
    run: Callable[[], object],
) -> list[tuple[int, float | None]]:
    kill_calls: list[tuple[int, float | None]] = []

    def fake_kill(pid: int, expected_start_time: float | None = None) -> list[int]:
        kill_calls.append((pid, expected_start_time))
        return [pid]

    with (
        patch("charlie_work.worker_fate.is_alive", return_value=True),
        patch("charlie_work.reconcile_worker_sweep.kill_process_tree", fake_kill),
        patch("charlie_work.process_utils.kill_process_tree", fake_kill),
    ):
        run()
    return kill_calls


@pytest.mark.parametrize(
    ("fix", "dry_run"),
    [(False, False), (False, True), (True, True)],
    ids=["mop-up", "dry-run-mop-up", "dry-run-mop-up-fix"],
)
def test_read_only_reconcile_never_kills_or_reaps_launch_stalled_worker(
    tmp_path: Path, fix: bool, dry_run: bool
) -> None:
    app, gh, sidecar_path = _launch_stalled_app(tmp_path, dry_run=dry_run)
    sidecar_before = sidecar_path.read_text(encoding="utf-8")

    kill_calls = _run_with_fake_kill(lambda: app.reconcile(fix=fix))

    # cli.py --fix help: without the flag Reconcile repairs nothing; a
    # dry-run app must not touch the host either.
    assert kill_calls == [], "read-only Reconcile killed a Worker process tree"
    assert sidecar_path.exists(), "read-only Reconcile reaped the Sidecar"
    assert sidecar_path.read_text(encoding="utf-8") == sidecar_before
    assert gh.labels_added == [] and gh.labels_removed == []


def test_dry_run_periodic_reconcile_never_kills_launch_stalled_worker(
    tmp_path: Path,
) -> None:
    """The periodic caller in a dry-run Repo pass passes fix=True,
    skip_dead_session_sweep=True and dry_run=True to ``_reconcile_locked``."""
    app, _gh, sidecar_path = _launch_stalled_app(tmp_path, dry_run=True)

    kill_calls = _run_with_fake_kill(
        lambda: app._reconcile_locked(fix=True, skip_dead_session_sweep=True, dry_run=True)
    )

    assert kill_calls == [], "dry-run Repo pass killed a Worker process tree"
    assert sidecar_path.exists(), "dry-run Repo pass reaped the Sidecar"


def test_mop_up_fix_still_kills_launch_stalled_worker(tmp_path: Path) -> None:
    app, _gh, sidecar_path = _launch_stalled_app(tmp_path, dry_run=False)
    sidecar_before = sidecar_path.read_text(encoding="utf-8")

    kill_calls = _run_with_fake_kill(lambda: app.reconcile(fix=True))

    assert kill_calls == [], "charlie mop-up --fix killed a Worker process tree"
    assert sidecar_path.exists(), "charlie mop-up --fix reaped the Sidecar"
    assert sidecar_path.read_text(encoding="utf-8") == sidecar_before


def test_live_periodic_reconcile_never_kills_launch_stalled_worker(tmp_path: Path) -> None:
    app, _gh, sidecar_path = _launch_stalled_app(tmp_path, dry_run=False)
    sidecar_before = sidecar_path.read_text(encoding="utf-8")

    kill_calls = _run_with_fake_kill(
        lambda: app._reconcile_locked(fix=True, skip_dead_session_sweep=True, dry_run=False)
    )

    assert kill_calls == [], "live Repo pass killed a Worker process tree"
    assert sidecar_path.exists(), "live Repo pass reaped the Sidecar"
    assert sidecar_path.read_text(encoding="utf-8") == sidecar_before


def test_live_fix_verify_round_never_kills_launch_stalled_worker(tmp_path: Path) -> None:
    app, gh, sidecar_path = _launch_stalled_app(
        tmp_path, dry_run=False, unrelated_merged_pr_drift=True
    )
    sidecar_before = sidecar_path.read_text(encoding="utf-8")
    result = None

    def run() -> None:
        nonlocal result
        result = app._reconcile_locked(fix=True, skip_dead_session_sweep=True, dry_run=False)

    kill_calls = _run_with_fake_kill(run)

    assert result is not None
    assert result.data["drift_before"] > 0
    assert gh.closed_issues == [123]
    assert kill_calls == [], "live fix verify round killed a Worker process tree"
    assert sidecar_path.exists(), "live fix verify round reaped the Sidecar"
    assert sidecar_path.read_text(encoding="utf-8") == sidecar_before
    assert result.data["fixed"] is True


@pytest.mark.parametrize(
    ("fix", "dry_run"),
    [(False, False), (False, True), (True, True)],
    ids=["mop-up", "dry-run-mop-up", "dry-run-mop-up-fix"],
)
def test_read_only_reconcile_leaves_dead_worker_sidecar_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fix: bool, dry_run: bool
) -> None:
    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    gh = FakeGitHub(prs=[], issues=[_issue(4805, [config.labels.in_progress])])
    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)
    sidecar = write_api_sidecar(sessions_dir, 4805, provider="example", pid=99996)
    (sessions_dir / "issue-4805.claude.log").write_text(
        "Error: 401 Unauthorized. Invalid API key.\n", encoding="utf-8"
    )
    before = sidecar.read_text(encoding="utf-8")
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)
    app.reconcile(fix=fix)

    assert sidecar.exists(), "read-only Reconcile reaped a dead Worker's Sidecar"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == json.loads(before)
