from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

import charlie_work.workflow as workflow_module
from _fakes_github import FakeGitHub
from _worktree_fixtures import _git, _init_repo as _init_repo_templated
from charlie_work.config import (
    AutoMergeConfig,
    LocalIssuesConfig,
    LocalLaneConfig,
    MainCiReclaimConfig,
    OrchestratorConfig,
    ReconcilePassConfig,
    ReviewDispatchConfig,
    WorkerRoleConfig,
)
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.main_ci_reclaim import MainCiReclaimResult
from charlie_work.paths import runtime_paths
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.command_result import CommandResult
from charlie_work.workflow import OrchestratorApp

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _reconcile_fixtures import _write_local_issue


def _init_repo(repo_root: Path) -> None:
    _init_repo_templated(repo_root)


def test_init_repo_goes_through_the_git_template(tmp_path: Path) -> None:
    import _git_templates
    from _worktree_fixtures import _git

    before = _git_templates._REGISTRY.materialized["plain"]
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert _git_templates._REGISTRY.materialized["plain"] == before + 1
    assert _git(repo, "rev-parse", "--verify", "main").stdout.strip()


def _config(*, local_enabled: bool) -> OrchestratorConfig:
    return OrchestratorConfig(
        reconcile_pass=ReconcilePassConfig(enabled=True, interval_minutes=30),
        main_ci_reclaim=MainCiReclaimConfig(enabled=True, workflow_filename="ci.yml"),
        worker=WorkerRoleConfig(harness="devin-shell"),
        local_issues=LocalIssuesConfig(enabled=local_enabled, issues_dir="docs/issues"),
    )


def _patch_lane_callees(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    reconcile_locked = Mock(return_value=CommandResult(True, "reconciled", {}))
    reclaim = Mock(
        return_value=MainCiReclaimResult(
            ok=True, tip_sha="tip", candidates_checked=0, cancelled=()
        )
    )
    monkeypatch.setattr(OrchestratorApp, "_reconcile_locked", reconcile_locked)
    monkeypatch.setattr(workflow_module, "reclaim_superseded_main_ci_runs", reclaim)
    return reconcile_locked, reclaim


def test_loop_pass_skips_pr_shaped_lanes_on_non_publishing_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _config(local_enabled=True)
    issues_dir = repo_root / config.local_issues.issues_dir
    issues_dir.mkdir(parents=True)
    gh = LocalFileGitHub(
        repo_root=repo_root,
        issues_dir=issues_dir,
        state_dir=config.runtime.state_dir,
    )
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh)
    reconcile_locked, reclaim = _patch_lane_callees(monkeypatch)

    result = app.loop()

    reconcile_locked.assert_called_once_with(fix=True, skip_dead_session_sweep=True, dry_run=False)
    reclaim.assert_not_called()

    assert result.ok is True
    state = load_state(paths.state_file)
    kinds = {e.get("kind") for e in state.get("events", [])}
    assert "worker_token_missing" not in kinds
    assert "reconcile_pass_completed" in kinds
    assert "reconcile_pass_failed" not in kinds
    assert not [k for k in kinds if str(k).startswith("main_ci_reclaim")]


def test_loop_pass_runs_pr_shaped_lanes_on_publishing_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _config(local_enabled=False)
    gh = FakeGitHub()
    gh.issues = []
    gh.prs = []
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh)
    reconcile_locked, reclaim = _patch_lane_callees(monkeypatch)

    app.loop()

    reconcile_locked.assert_called_once()
    reclaim.assert_called_once()

    state = load_state(paths.state_file)
    kinds = {e.get("kind") for e in state.get("events", [])}
    assert "reconcile_pass_completed" in kinds
    assert "worker_token_missing" not in kinds


@pytest.fixture
def _committed_tracker_repo(tmp_path: Path) -> tuple[Path, OrchestratorConfig, Path]:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _config(local_enabled=True)
    issues_dir = repo_root / config.local_issues.issues_dir
    _write_local_issue(
        issues_dir,
        131,
        "closed-escalated",
        "closed escalated",
        "closed",
        f"[{config.labels.done}]",
        "merged already.",
    )
    _write_local_issue(
        issues_dir,
        132,
        "open-escalated",
        "open escalated",
        "open",
        f"[{config.labels.human_needed}]",
        "waiting on human.",
    )
    _git(repo_root, "add", "--", config.local_issues.issues_dir)
    _git(repo_root, "commit", "-m", "seed tracker issues")
    return repo_root, config, issues_dir


def test_loop_pass_reconcile_finalizes_closed_escalated_issue_on_local_backend(
    _committed_tracker_repo: tuple[Path, OrchestratorConfig, Path],
) -> None:
    repo_root, config, issues_dir = _committed_tracker_repo
    gh = LocalFileGitHub(
        repo_root=repo_root,
        issues_dir=issues_dir,
        state_dir=config.runtime.state_dir,
    )
    paths = runtime_paths(repo_root, config.runtime.state_dir)

    state = empty_state()
    state["issues"]["131"] = {"number": 131, "status": "escalated"}
    state["issues"]["132"] = {
        "number": 132,
        "status": "escalated",
        "terminal_since": datetime.now(UTC).isoformat(),
    }
    save_state(paths.state_file, state)

    app = OrchestratorApp(repo_root, paths, config, gh)

    result = app.loop()
    assert result.ok is True

    state = load_state(paths.state_file)
    assert state["issues"]["131"]["status"] == "closed"
    assert state["issues"]["132"]["status"] == "escalated"

    events = state.get("events", [])
    kinds = {e.get("kind") for e in events}
    assert "reconcile_pass_completed" in kinds
    assert "reconcile_pass_failed" not in kinds
    assert any(
        e.get("kind") == "reconcile"
        and e.get("payload", {}).get("kind") == "state_active_status_issue_closed"
        and e.get("payload", {}).get("issue_number") == 131
        for e in events
    )
    assert workflow_module.sink_census(state) == {132}


def _write_review_ready_issue(issues_dir: Path, number: int) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    path = issues_dir / f"{number:03d}_issue.md"
    path.write_text(
        f'---\ntitle: "issue {number}"\nstate: open\nlabels: ["agent:review-ready"]\n---\nBody.\n',
        encoding="utf-8",
    )
    return path


def _kill_switch_config(
    *, review_dispatch: bool, auto_merge: bool, stall_hours: float = 12.0
) -> OrchestratorConfig:
    return OrchestratorConfig(
        local_issues=LocalIssuesConfig(enabled=True, issues_dir="docs/issues"),
        review_dispatch=ReviewDispatchConfig(enabled=review_dispatch),
        auto_merge=AutoMergeConfig(enabled=auto_merge),
        local_lane=LocalLaneConfig(kill_switch_stall_hours=stall_hours),
    )


def _local_app(repo_root: Path, config: OrchestratorConfig):
    issues_dir = repo_root / config.local_issues.issues_dir
    issues_dir.mkdir(parents=True, exist_ok=True)
    gh = LocalFileGitHub(
        repo_root=repo_root,
        issues_dir=issues_dir,
        state_dir=config.runtime.state_dir,
    )
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    return OrchestratorApp(repo_root, paths, config, gh), paths, issues_dir


def _seed_issue_age(paths, number: int, *, updated_at: str) -> None:
    state = empty_state()
    state["issues"][str(number)] = {"updated_at": updated_at}
    save_state(paths.state_file, state)


def _stall_events(paths) -> list[dict]:
    return [
        e
        for e in load_state(paths.state_file).get("events", [])
        if e.get("kind") == "local_lane_kill_switch_stalled"
    ]


def _iso_hours_ago(hours: float, *, now: datetime) -> str:
    return (now - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def test_local_lane_kill_switch_stalled_when_review_dispatch_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=False, auto_merge=True)
    app, paths, issues_dir = _local_app(repo_root, config)
    _write_review_ready_issue(issues_dir, 5)
    now = datetime.now(UTC)
    _seed_issue_age(paths, 5, updated_at=_iso_hours_ago(48, now=now))
    dispatch_reviewers = Mock(return_value={"launched": [], "claimed": []})
    monkeypatch.setattr(OrchestratorApp, "_local_dispatch_reviewers", dispatch_reviewers)

    app._local_lane(now=now)

    dispatch_reviewers.assert_not_called()
    events = _stall_events(paths)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["switch"] == "review_dispatch.enabled"
    assert payload["issue_numbers"] == [5]
    assert payload["oldest_age_hours"] > 12.0
    assert payload["threshold_hours"] == 12.0

    app._local_lane(now=now)
    assert len(_stall_events(paths)) == 2


def test_local_lane_kill_switch_stalled_when_auto_merge_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=True, auto_merge=False)
    app, paths, issues_dir = _local_app(repo_root, config)
    _write_review_ready_issue(issues_dir, 5)
    now = datetime.now(UTC)
    _seed_issue_age(paths, 5, updated_at=_iso_hours_ago(48, now=now))
    merge_approved = Mock(return_value=[])
    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", merge_approved)

    app._local_lane(now=now)

    merge_approved.assert_not_called()
    events = _stall_events(paths)
    assert len(events) == 1
    assert events[0]["payload"]["switch"] == "auto_merge.enabled"


def test_local_lane_kill_switch_stalled_emits_per_disabled_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=False, auto_merge=False)
    app, paths, issues_dir = _local_app(repo_root, config)
    _write_review_ready_issue(issues_dir, 5)
    now = datetime.now(UTC)
    _seed_issue_age(paths, 5, updated_at=_iso_hours_ago(48, now=now))
    monkeypatch.setattr(OrchestratorApp, "_local_dispatch_reviewers", Mock())
    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", Mock())

    app._local_lane(now=now)

    events = _stall_events(paths)
    assert len(events) == 2
    assert {e["payload"]["switch"] for e in events} == {
        "review_dispatch.enabled",
        "auto_merge.enabled",
    }


def test_local_lane_kill_switch_quiet_under_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=False, auto_merge=True)
    app, paths, issues_dir = _local_app(repo_root, config)
    _write_review_ready_issue(issues_dir, 5)
    now = datetime.now(UTC)
    _seed_issue_age(paths, 5, updated_at=_iso_hours_ago(1, now=now))
    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", Mock(return_value=[]))

    app._local_lane(now=now)

    assert _stall_events(paths) == []


def test_local_lane_kill_switch_quiet_when_switches_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=True, auto_merge=True)
    app, paths, issues_dir = _local_app(repo_root, config)
    _write_review_ready_issue(issues_dir, 5)
    now = datetime.now(UTC)
    _seed_issue_age(paths, 5, updated_at=_iso_hours_ago(48, now=now))
    monkeypatch.setattr(
        OrchestratorApp,
        "_local_dispatch_reviewers",
        Mock(return_value={"launched": [], "claimed": []}),
    )
    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", Mock(return_value=[]))

    app._local_lane(now=now)

    assert _stall_events(paths) == []


def test_local_lane_kill_switch_quiet_on_publishing_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=False, auto_merge=False)
    gh = FakeGitHub()
    gh.issues = []
    gh.prs = []
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh)

    result = app._local_lane(now=datetime.now(UTC))

    assert result.ok is True
    assert _stall_events(paths) == []


def test_local_lane_kill_switch_ages_from_issue_file_mtime_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=False, auto_merge=True)
    app, paths, issues_dir = _local_app(repo_root, config)
    issue_path = _write_review_ready_issue(issues_dir, 5)
    old = (datetime.now(UTC) - timedelta(hours=48)).timestamp()
    os.utime(issue_path, (old, old))
    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", Mock(return_value=[]))

    app._local_lane(now=datetime.now(UTC))

    events = _stall_events(paths)
    assert len(events) == 1
    assert events[0]["payload"]["issue_numbers"] == [5]


def test_local_lane_kill_switch_muted_when_stall_hours_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _kill_switch_config(review_dispatch=False, auto_merge=True, stall_hours=0)
    app, paths, issues_dir = _local_app(repo_root, config)
    _write_review_ready_issue(issues_dir, 5)
    now = datetime.now(UTC)
    _seed_issue_age(paths, 5, updated_at=_iso_hours_ago(48, now=now))
    dispatch_reviewers = Mock(return_value={"launched": [], "claimed": []})
    monkeypatch.setattr(OrchestratorApp, "_local_dispatch_reviewers", dispatch_reviewers)
    monkeypatch.setattr(OrchestratorApp, "_local_merge_approved", Mock(return_value=[]))

    app._local_lane(now=now)

    dispatch_reviewers.assert_not_called()
    assert _stall_events(paths) == []
