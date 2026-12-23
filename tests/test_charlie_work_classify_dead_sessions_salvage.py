from __future__ import annotations

import json
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from unittest.mock import patch
import pytest
from _dead_session_fixtures import (
    _git,
    _write_dead_session_sidecar,
    _make_classify_state,
)
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from _worktree_fixtures import (
    _init_bare_remote_and_clone,
    _setup_completed_worktree,
)
from charlie_work import github as github_module
from charlie_work.config import (
    OrchestratorConfig,
    PostMortemConfig,
)
from charlie_work.state import load_state


def test_classify_dead_sessions_salvages_completed_unpublished_work(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 252)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 252, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 252,
            "title": "Test issue",
            "url": "https://example.test/issues/252",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.pr_create_return = 101

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    remote_refs = _git(remote, "show-ref")
    assert "agent/issue-252" in remote_refs.stdout
    assert len(gh.prs_created) == 1
    assert gh.prs_created[0]["head"] == branch
    assert gh.prs_created[0]["base"] == "main"

    assert (252, config.labels.in_progress) in gh.labels_removed
    assert (252, config.labels.pr_open) in gh.labels_added

    assert not (sessions_dir / "issue-252.json").exists()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    events = [e for e in state["events"] if e["kind"] == "session_salvaged"]
    assert len(events) == 1
    assert events[0]["payload"]["issue_number"] == 252
    assert events[0]["payload"]["pr_number"] == 101


def test_classify_dead_sessions_dirty_worktree_with_commits_salvaged(tmp_path: Path) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 253, dirty=True)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 253, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 253,
            "title": "Test issue",
            "url": "https://example.test/issues/253",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.pr_create_return = 101

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    remote_refs = _git(remote, "show-ref")
    assert branch in remote_refs.stdout
    assert len(gh.prs_created) == 1
    assert gh.prs_created[0]["head"] == branch
    assert (253, config.labels.in_progress) in gh.labels_removed
    assert (253, config.labels.pr_open) in gh.labels_added
    assert (253, config.labels.ready) not in gh.labels_added

    state = json.loads(state_file.read_text(encoding="utf-8"))
    events = [e for e in state["events"] if e["kind"] == "session_salvaged"]
    assert len(events) == 1
    assert events[0]["payload"]["issue_number"] == 253


def test_classify_dead_sessions_skips_salvage_when_issue_closed(tmp_path: Path) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1221)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 1221, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 1221,
            "title": "Salvage race",
            "url": "https://example.test/issues/1221",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "CLOSED",
        }
    ]
    gh.pr_create_return = 999

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    assert not gh.prs_created
    assert (1221, config.labels.in_progress) not in gh.labels_removed
    assert (1221, config.labels.ready) not in gh.labels_added

    state = json.loads(state_file.read_text(encoding="utf-8"))
    skip_events = [e for e in state["events"] if e["kind"] == "salvage_skipped_already_landed"]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["issue_number"] == 1221
    assert skip_events[0]["payload"]["reason"] == "issue_closed"
    assert "removed_labels" not in skip_events[0]["payload"]
    assert skip_events[0]["payload"]["active_labels"] == [config.labels.in_progress]
    assert not [e for e in state["events"] if e["kind"] == "session_salvaged"]


def test_classify_dead_sessions_skips_salvage_when_pr_merged(tmp_path: Path) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1221)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 1221, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 1221,
            "title": "Salvage race",
            "url": "https://example.test/issues/1221",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = [
        {
            "number": 1217,
            "title": "Fix #1221",
            "url": "https://example.test/pull/1217",
            "headRefName": branch,
            "baseRefName": "main",
            "headRefOid": "sha-merged",
            "body": "Closes #1221",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]
    gh.pr_create_return = 999

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    assert not gh.prs_created
    state = json.loads(state_file.read_text(encoding="utf-8"))
    skip_events = [e for e in state["events"] if e["kind"] == "salvage_skipped_already_landed"]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["issue_number"] == 1221
    assert skip_events[0]["payload"]["reason"] == "pr_merged"
    assert "removed_labels" not in skip_events[0]["payload"]
    assert skip_events[0]["payload"]["active_labels"] == [config.labels.in_progress]
    assert not [e for e in state["events"] if e["kind"] == "session_salvaged"]


def test_classify_dead_sessions_skips_salvage_when_branch_empty_diff(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1221)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 1221, branch, worktree_path)

    _git(repo_root, "push", "origin", branch)

    clone2 = tmp_path / "clone2"
    clone2.mkdir(parents=True, exist_ok=True)
    _git(clone2, "init", "--initial-branch=main")
    _git(clone2, "config", "user.email", "test@example.test")
    _git(clone2, "config", "user.name", "Test User")
    _git(clone2, "config", "commit.gpgSign", "false")
    _git(clone2, "remote", "add", "origin", str(remote))
    _git(clone2, "fetch", "origin")
    _git(clone2, "merge", "--ff-only", f"origin/{branch}")
    _git(clone2, "push", "origin", "main")

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 1221,
            "title": "Salvage race",
            "url": "https://example.test/issues/1221",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.pr_create_return = 999

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    assert not gh.prs_created
    state = json.loads(state_file.read_text(encoding="utf-8"))
    skip_events = [e for e in state["events"] if e["kind"] == "salvage_skipped_already_landed"]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["issue_number"] == 1221
    assert skip_events[0]["payload"]["reason"] == "empty_diff"
    assert "removed_labels" not in skip_events[0]["payload"]
    assert skip_events[0]["payload"]["active_labels"] == [config.labels.in_progress]
    assert not [e for e in state["events"] if e["kind"] == "session_salvaged"]


def test_classify_dead_sessions_salvage_proceeds_when_merged_pr_search_fails(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1221)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 1221, branch, worktree_path)

    config = OrchestratorConfig()

    class FakeGitHubFailingMergeSearch(FakeGitHub):
        def merged_prs_for_issue(self, issue_number: int, branch_prefix: str):
            return github_module._MergedPRSearchResult(
                [{"number": 1217, "state": "MERGED"}], ok=False
            )

    gh = FakeGitHubFailingMergeSearch(repo_root=repo_root)
    gh.issues = [
        {
            "number": 1221,
            "title": "Salvage race",
            "url": "https://example.test/issues/1221",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.pr_create_return = 888

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    assert len(gh.prs_created) == 1
    assert gh.prs_created[0]["head"] == branch
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not [e for e in state["events"] if e["kind"] == "salvage_skipped_already_landed"]
    salvaged = [e for e in state["events"] if e["kind"] == "session_salvaged"]
    assert len(salvaged) == 1
    assert salvaged[0]["payload"]["pr_number"] == 888


def test_classify_dead_sessions_salvage_push_failure_fallback(tmp_path: Path) -> None:
    from charlie_work.dead_worker_sweep import effects_pr as workflow_module
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 255)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 255, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [
        {
            "number": 255,
            "title": "Test issue",
            "url": "https://example.test/issues/255",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.pr_create_return = 101

    original_push_branch = workflow_module.push_branch
    workflow_module.push_branch = lambda repo, br, worktree_path=None, **kw: (
        False,
        "simulated push failure",
    )
    try:
        _classify_dead_sessions_and_update_throttle_state(
            sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
        )
    finally:
        workflow_module.push_branch = original_push_branch

    assert not gh.prs_created
    assert (255, config.labels.in_progress) in gh.labels_removed
    assert (255, config.labels.ready) in gh.labels_added

    state = json.loads(state_file.read_text(encoding="utf-8"))
    events = [e for e in state["events"] if e["kind"] == "session_failed_relabeled"]
    assert len(events) == 1
    assert events[0]["payload"].get("salvage_failed") is True


def test_classify_dead_sessions_dead_api_session_settles_budget_ledger(
    tmp_path: Path,
) -> None:
    from _api_budget_fixtures import (
        api_worker_config,
        ledger_entries,
        write_api_events,
        write_api_sidecar,
    )
    from charlie_work.config import PostMortemConfig
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    sessions_dir, state_file = _make_classify_state(tmp_path)
    write_api_sidecar(sessions_dir, 42, provider="example")
    write_api_events(sessions_dir, 42)

    gh = FakeGitHub()
    gh.issues = [
        {
            "number": 42,
            "title": "Test issue",
            "url": "https://example.test/issues/42",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = []

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    sessions = ledger_entries(state_file.parent)
    assert len(sessions) == 1, "dead api session must settle into the ledger"
    entry = sessions[0]
    assert entry.issue == 42
    assert entry.provider == "example"
    assert entry.model == "example-model"
    assert entry.usd == pytest.approx(6.15)


def test_classify_dead_sessions_launch_failed_api_session_settles_budget_ledger(
    tmp_path: Path,
) -> None:
    from _api_budget_fixtures import (
        api_worker_config,
        ledger_entries,
        write_api_events,
        write_api_sidecar,
    )
    from charlie_work.config import PostMortemConfig
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    sessions_dir, state_file = _make_classify_state(tmp_path)
    write_api_sidecar(sessions_dir, 43, provider="example", error="launch failed", pid=None)
    write_api_events(sessions_dir, 43)

    gh = FakeGitHub()
    gh.issues = [
        {
            "number": 43,
            "title": "Test issue",
            "url": "https://example.test/issues/43",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = []

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    sessions = ledger_entries(state_file.parent)
    assert len(sessions) == 1, "launch-failed api session must settle into the ledger"
    entry = sessions[0]
    assert entry.issue == 43
    assert entry.provider == "example"
    assert entry.usd == pytest.approx(6.15)


def test_classify_dead_sessions_api_provider_auth_classification(
    tmp_path: Path,
) -> None:
    from _api_budget_fixtures import api_worker_config, write_api_sidecar
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    sessions_dir, state_file = _make_classify_state(tmp_path)
    write_api_sidecar(sessions_dir, 4803, provider="example", pid=99997)

    log_path = sessions_dir / "issue-4803.claude.log"
    log_path.write_text("Error: 403 Forbidden. Authentication failed.\n", encoding="utf-8")

    gh = FakeGitHub()
    gh.issues = [
        {
            "number": 4803,
            "title": "Test issue",
            "url": "https://example.test/issues/4803",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = []

    before = datetime.now(UTC)
    with patch("charlie_work.worker_fate.is_alive", return_value=False):
        reaped = _classify_dead_sessions_and_update_throttle_state(
            sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
        )

    api_reaped = [r for r in reaped if r["issue_number"] == 4803]
    assert len(api_reaped) == 1
    assert api_reaped[0]["failure_kind"] == "provider_auth"
    assert api_reaped[0]["adapter_kind"] == "api"

    state = load_state(state_file)
    throttled_until = state.get("throttled_until")
    assert throttled_until is not None
    throttle_time = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    assert before + timedelta(hours=23) <= throttle_time <= before + timedelta(hours=25)


def test_classify_dead_sessions_launch_failed_api_provider_auth(
    tmp_path: Path,
) -> None:
    from _api_budget_fixtures import api_worker_config, write_api_sidecar
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        api_worker=api_worker_config(),
        post_mortem=PostMortemConfig(enabled=False),
    )
    sessions_dir, state_file = _make_classify_state(tmp_path)
    write_api_sidecar(sessions_dir, 4804, provider="example", pid=None, error="launch failed")

    log_path = sessions_dir / "issue-4804.claude.log"
    log_path.write_text("Error: 401 Unauthorized\n", encoding="utf-8")

    gh = FakeGitHub()
    gh.issues = [
        {
            "number": 4804,
            "title": "Test issue",
            "url": "https://example.test/issues/4804",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = []

    with patch("charlie_work.worker_fate.is_alive", return_value=False):
        reaped = _classify_dead_sessions_and_update_throttle_state(
            sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
        )

    api_reaped = [r for r in reaped if r["issue_number"] == 4804]
    assert len(api_reaped) == 1
    assert api_reaped[0]["failure_kind"] == "provider_auth"
    assert api_reaped[0]["adapter_kind"] == "api"
