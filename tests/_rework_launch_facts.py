"""Seed builders and fakes for rework-launch characterization tests."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _rework_dispatch_fixtures import _TwoReworkIssuesGitHub
from charlie_work.adapters import SessionDispatchResult
from charlie_work.config import (
    WRITER_MARKER_FILENAME,
    DispatchConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.host.fakes import FakeProcessProbe, FakeWorkerLauncher
from charlie_work.janitor import _calculate_patch_id
from charlie_work.paths import RuntimePaths, runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp
from charlie_work.worktree import worktree_path_for_branch

ISSUE_NUMBER = 123
PR_NUMBER = 456
SECOND_ISSUE_NUMBER = 124
SECOND_PR_NUMBER = 457
DEFAULT_HEAD_SHA = "sha-abc123"
MOVED_HEAD_SHA = "sha-new-head"
BRANCH_NAME = "agent/issue-123-fix-search"
LAUNCH_PID = 424242

OLD_DIFF = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+first\n"
NEW_DIFF = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+second\n"

NO_REVIEWED_HEAD = "no_reviewed_head"
LIVE_HEAD_UNKNOWN = "live_head_unknown"
NO_OP_CAP = "no_op_cap"
PURE_DEATH_LOOP = "pure_death_loop"
BLOCKED_ENVIRONMENT = "blocked_environment"
SYNC_MERGE_ONLY = "sync_merge_only"
PATCH_ID_UNKNOWN = "patch_id_unknown"
STILL_CONFLICTING = "still_conflicting"
REWORK_PUSHED = "rework_pushed"
REAPABLE_WRITER = "reapable_writer"
SALVAGEABLE = "salvageable"
REVIEW_REFUSES = "review_refuses"
CONFLICT_FALLBACK = "conflict_fallback"


@dataclass(frozen=True)
class ReworkBranchSite:
    app: OrchestratorApp
    gh: ReworkLaunchFactsGitHub
    paths: RuntimePaths
    config: OrchestratorConfig


class ReworkLaunchFactsGitHub(_TwoReworkIssuesGitHub):
    """``_TwoReworkIssuesGitHub`` with lazy-read counters and label-time state snapshots."""

    def __init__(self, state_file: Path, *, include_second: bool = False) -> None:
        super().__init__()
        if not include_second:
            self.issues = self.issues[:1]
            self.prs = self.prs[:1]
        self._state_file = state_file
        self.pr_diff_calls: list[int] = []
        self.pr_view_calls: list[int] = []
        self.pr_view_overrides: dict[int, dict[str, Any]] = {}
        self.label_statuses: list[tuple[int, str, str | None]] = []

    def pr_diff(self, number: int):
        self.pr_diff_calls.append(number)
        return super().pr_diff(number)

    def pr_view(self, number: int, *, fields: str | None = None):
        self.pr_view_calls.append(number)
        pr = super().pr_view(number, fields=fields)
        pr.update(self.pr_view_overrides.get(number, {}))
        return pr

    def add_issue_label(self, number: int, label: str) -> bool:
        self.label_statuses.append((number, label, self._on_disk_issue_status(number)))
        return super().add_issue_label(number, label)

    def _on_disk_issue_status(self, number: int) -> str | None:
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        entry = state.get("issues", {}).get(str(number), {})
        return entry.get("status") if isinstance(entry, dict) else None


def rework_launch_config() -> OrchestratorConfig:
    """The rework characterization config: cap 3, command workers, governor terms off."""
    return OrchestratorConfig(
        worker=WorkerRoleConfig(harness="command"),
        watchdog=WatchdogConfig(max_auto_redispatch=3, redispatch_window_minutes=240),
        dispatch=DispatchConfig(
            max_concurrent_sessions=0,
            max_open_agent_prs=0,
            ci_capacity_headroom_ratio=0.0,
            host_load_max_pytest_processes=0,
            host_load_max_pytest_trees=0,
        ),
    )


def _recent_stamps(count: int) -> list[str]:
    now = datetime.now(UTC)
    return [
        (now - timedelta(minutes=index + 1)).isoformat().replace("+00:00", "Z")
        for index in range(count)
    ]


def _branch_entries(row: str) -> tuple[dict[str, Any], dict[str, Any]]:
    issue_extra: dict[str, Any] = {}
    pr_extra: dict[str, Any] = {}
    if row == LIVE_HEAD_UNKNOWN:
        pr_extra["reviewed_head_sha"] = DEFAULT_HEAD_SHA
    elif row == NO_OP_CAP:
        issue_extra["redispatch_at"] = _recent_stamps(3)
        pr_extra["reviewed_head_sha"] = DEFAULT_HEAD_SHA
    elif row in (PURE_DEATH_LOOP, SALVAGEABLE):
        issue_extra["redispatch_at"] = _recent_stamps(3)
        issue_extra["worker_death_at"] = _recent_stamps(3)
        if row == SALVAGEABLE:
            issue_extra["branch_name"] = BRANCH_NAME
        pr_extra["reviewed_head_sha"] = DEFAULT_HEAD_SHA
    elif row in (BLOCKED_ENVIRONMENT, REAPABLE_WRITER):
        issue_extra["blocked_environment_at"] = _recent_stamps(3)
    elif row == SYNC_MERGE_ONLY:
        pr_extra["reviewed_head_sha"] = DEFAULT_HEAD_SHA
        pr_extra["reviewed_patch_id"] = _calculate_patch_id(NEW_DIFF)
    elif row == PATCH_ID_UNKNOWN:
        pr_extra["reviewed_head_sha"] = DEFAULT_HEAD_SHA
    elif row in (STILL_CONFLICTING, REWORK_PUSHED, REVIEW_REFUSES, CONFLICT_FALLBACK):
        pr_extra["reviewed_head_sha"] = DEFAULT_HEAD_SHA
        pr_extra["reviewed_patch_id"] = _calculate_patch_id(OLD_DIFF)
    elif row != NO_REVIEWED_HEAD:
        raise ValueError(f"unknown rework branch row: {row}")
    return issue_extra, pr_extra


def seed_rework_branch(
    paths: RuntimePaths,
    row: str,
    *,
    issue_number: int = ISSUE_NUMBER,
    pr_number: int = PR_NUMBER,
) -> None:
    """Write one rework issue entry, one PR entry, and that PR's rework prompt."""
    issue_extra, pr_extra = _branch_entries(row)
    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(issue_number)] = {
            "number": issue_number,
            "title": "Fix search" if issue_number == ISSUE_NUMBER else "Another issue",
            "url": f"https://example.test/issues/{issue_number}",
            "status": "rework_requested",
            **issue_extra,
        }
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "status": "needs_rework",
            **pr_extra,
        }
        save_state(paths.state_file, state)
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "rework-prompt.md").write_text("rework prompt", encoding="utf-8")


def configure_branch_github(
    gh: ReworkLaunchFactsGitHub, row: str, config: OrchestratorConfig
) -> None:
    """Shape the fake GitHub rows for one named branch seed."""
    for issue in gh.issues:
        issue["labels"] = [{"name": config.labels.needs_rework}]
    pr = gh.prs[0]
    if row == LIVE_HEAD_UNKNOWN:
        pr["headRefOid"] = ""
        gh.pr_head_shas[PR_NUMBER] = ""
    if row in (
        SYNC_MERGE_ONLY,
        PATCH_ID_UNKNOWN,
        STILL_CONFLICTING,
        REWORK_PUSHED,
        REVIEW_REFUSES,
        CONFLICT_FALLBACK,
    ):
        pr["headRefOid"] = MOVED_HEAD_SHA
        gh.pr_head_shas[PR_NUMBER] = MOVED_HEAD_SHA
        gh.diffs[PR_NUMBER] = NEW_DIFF
    if row == STILL_CONFLICTING:
        pr["mergeStateStatus"] = "DIRTY"
    if row == CONFLICT_FALLBACK:
        pr.pop("mergeable", None)
        pr["mergeStateStatus"] = "CLEAN"
        gh.pr_view_overrides[PR_NUMBER] = {
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
        }
    if row in (REWORK_PUSHED, REVIEW_REFUSES):
        pr["mergeable"] = "MERGEABLE"
        pr["mergeStateStatus"] = "CLEAN"
    if row == REVIEW_REFUSES:
        pr["isDraft"] = True
        gh.pr_ready_ok = False


def _plant_writer_marker(site: ReworkBranchSite) -> None:
    wt_path = worktree_path_for_branch(
        site.app.repo_root,
        BRANCH_NAME,
        site.app._layout.worktrees,
    )
    wt_path.mkdir(parents=True, exist_ok=True)
    marker = {
        "pid": 1234,
        "session_id": "foreign-session",
        "started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        "kind": "worker",
        "process_start_time": 1234567890.0,
    }
    (wt_path / WRITER_MARKER_FILENAME).write_text(json.dumps(marker), encoding="utf-8")


def build_branch_site(root: Path, row: str, *, dry_run: bool = False) -> ReworkBranchSite:
    config = rework_launch_config()
    paths = runtime_paths(root, config.runtime.state_dir)
    seed_rework_branch(paths, row)
    gh = ReworkLaunchFactsGitHub(paths.state_file)
    configure_branch_github(gh, row, config)
    app = OrchestratorApp(root, paths, config, gh, dry_run=dry_run)
    site = ReworkBranchSite(app=app, gh=gh, paths=paths, config=config)
    if row == REAPABLE_WRITER:
        _plant_writer_marker(site)
    return site


def build_two_branch_site(root: Path) -> ReworkBranchSite:
    """Two live candidates: issue 123 over the no-op cap, issue 124 launchable."""
    config = rework_launch_config()
    paths = runtime_paths(root, config.runtime.state_dir)
    seed_rework_branch(paths, NO_OP_CAP)
    seed_rework_branch(
        paths,
        NO_REVIEWED_HEAD,
        issue_number=SECOND_ISSUE_NUMBER,
        pr_number=SECOND_PR_NUMBER,
    )
    gh = ReworkLaunchFactsGitHub(paths.state_file, include_second=True)
    configure_branch_github(gh, NO_OP_CAP, config)
    gh.issues[1]["labels"] = [{"name": config.labels.needs_rework}]
    app = OrchestratorApp(root, paths, config, gh)
    return ReworkBranchSite(app=app, gh=gh, paths=paths, config=config)


def install_successful_worker_launcher(fake_host: Any) -> FakeWorkerLauncher:
    """Install a launcher whose successful pid is dead to the fake process probe."""

    def launched(_repo_root, _manifest, _results, settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter=settings.adapter,
                ok=True,
                pid=LAUNCH_PID,
                process_start_time=1.0,
            )
            for request in requests
        ]

    launcher = FakeWorkerLauncher([launched])
    fake_host(worker_launch=launcher, probe=FakeProcessProbe({}))
    return launcher


def build_branch_pair(
    root: Path, row: str, fake_host: Any
) -> tuple[ReworkBranchSite, ReworkBranchSite]:
    install_successful_worker_launcher(fake_host)
    dry = build_branch_site(root / "dry", row, dry_run=True)
    live = build_branch_site(root / "live", row)
    return dry, live
