from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest

from charlie_work.config import (
    DETERMINISTIC_ESCALATION_FAILURE_KINDS,
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.cross_repo_gate import (
    CrossRepoGateResult,
    cross_repo_scope_gate,
)
from charlie_work.fleet_registry import managed_repo_names
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.worktree import create_worktree
from charlie_work.write_gate import WriteGate

from _dead_session_fixtures import _make_classify_state, _write_dead_session_sidecar
from _fakes_github import FakeGitHub
from _host_fixtures import host_probe
from _worktree_fixtures import (
    _git,
    _init_bare_remote_and_clone,
    _wt_scratch as _register_wt_scratch,  # noqa: F401 -- registers the wt_scratch fixture (shallow tmp dir for real ``git worktree add``)
)


def test_empty_managed_repos_passes() -> None:
    result = cross_repo_scope_gate("job-cannon: fix the docs", "", "charlie-work", frozenset())
    assert result.passed
    assert "no other managed repos" in result.reason


def test_title_names_other_managed_repo_blocks() -> None:
    result = cross_repo_scope_gate(
        "job-cannon: docs/devin-orchestration/ ... stale",
        "Body text about job-cannon files.",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon"}),
    )
    assert not result.passed
    assert "cross_repo_scope" in result.reason
    assert "job-cannon" in result.reason
    assert "charlie-work" in result.reason


def test_title_names_dispatching_repo_passes() -> None:
    result = cross_repo_scope_gate(
        "charlie-work: fix the dispatch logic",
        "",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon"}),
    )
    assert result.passed


def test_title_does_not_name_any_repo_passes() -> None:
    result = cross_repo_scope_gate(
        "Fix the search function in the worker",
        "",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon"}),
    )
    assert result.passed


def test_title_mentions_repo_not_as_prefix_passes() -> None:
    result = cross_repo_scope_gate(
        "Coordinate with job-cannon on the shared API",
        "",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon"}),
    )
    assert result.passed


def test_case_insensitive_title_match() -> None:
    result = cross_repo_scope_gate(
        "Job-Cannon: fix the docs",
        "",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon"}),
    )
    assert not result.passed


def test_leading_whitespace_in_title_handled() -> None:
    result = cross_repo_scope_gate(
        "  job-cannon: fix the docs",
        "",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon"}),
    )
    assert not result.passed


def test_dispatching_repo_not_in_managed_set_blocks() -> None:
    result = cross_repo_scope_gate(
        "job-cannon: fix the docs",
        "",
        "some-other-repo",
        frozenset({"job-cannon"}),
    )
    assert not result.passed


def test_multiple_other_repos_one_matches_blocks() -> None:
    result = cross_repo_scope_gate(
        "ci-fleet: fix the runner allocation",
        "",
        "charlie-work",
        frozenset({"charlie-work", "job-cannon", "ci-fleet"}),
    )
    assert not result.passed
    assert "ci-fleet" in result.reason


def test_result_type_is_cross_repo_gate_result() -> None:
    result = cross_repo_scope_gate(
        "job-cannon: fix", "", "charlie-work", frozenset({"charlie-work", "job-cannon"})
    )
    assert isinstance(result, CrossRepoGateResult)


def _write_fleet_registry(fleet_dir: Path, repos: dict[str, dict[str, str]]) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    fleet_json = fleet_dir / "fleet.json"
    data = {"version": 1, "repos": repos}
    fleet_json.write_text(json.dumps(data), encoding="utf-8")


def test_managed_repo_names_extracts_repo_segments(tmp_path: Path) -> None:
    _write_fleet_registry(
        tmp_path,
        {
            "Senkichi/charlie-work": {"repo_root": "/tmp/cw"},
            "Senkichi/job-cannon": {"repo_root": "/tmp/jc"},
        },
    )
    names = managed_repo_names(str(tmp_path))
    assert names == frozenset({"charlie-work", "job-cannon"})


def test_managed_repo_names_empty_registry(tmp_path: Path) -> None:
    names = managed_repo_names(str(tmp_path))
    assert names == frozenset()


def test_managed_repo_names_single_repo(tmp_path: Path) -> None:
    _write_fleet_registry(
        tmp_path,
        {"Senkichi/charlie-work": {"repo_root": "/tmp/cw"}},
    )
    names = managed_repo_names(str(tmp_path))
    assert names == frozenset({"charlie-work"})


def test_managed_repo_names_corrupt_registry_returns_empty(tmp_path: Path) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "fleet.json").write_text("not valid json", encoding="utf-8")
    names = managed_repo_names(str(tmp_path))
    assert names == frozenset()


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _make_fleet_dir(tmp_path: Path) -> Path:
    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir,
        {
            "Senkichi/charlie-work": {"repo_root": "/tmp/cw"},
            "Senkichi/job-cannon": {"repo_root": "/tmp/jc"},
        },
    )
    return fleet_dir


def _charlie_work_gh(repo_root: Path) -> FakeGitHub:
    gh = FakeGitHub(repo_root=repo_root)
    gh.name_with_owner = lambda: "Senkichi/charlie-work"  # type: ignore[method-assign]
    return gh


def test_orphan_sweep_escalates_cross_repo_scoped_issue(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fleet_dir = _make_fleet_dir(tmp_path)

    issue_number = 709
    state = load_state(paths.state_file)
    state["issues"][str(issue_number)] = {
        "status": "dispatched",
        "dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    fake_gh = _charlie_work_gh(tmp_path)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "job-cannon: docs/devin-orchestration/ ... stale",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
            fleet_dir_override=str(fleet_dir),
        )

    state = load_state(paths.state_file)
    entry = state["issues"][str(issue_number)]

    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "cross_repo_hop"

    assert (issue_number, config.labels.in_progress) in fake_gh.labels_removed
    assert (issue_number, config.labels.human_needed) in fake_gh.labels_added
    assert (issue_number, config.labels.ready) not in fake_gh.labels_added

    events = [e for e in state["events"] if e["kind"] == "session_failed_escalated"]
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "cross_repo_hop"


class _CrossRepoDeadSession(NamedTuple):
    sessions_dir: Path
    state_file: Path
    fleet_dir: Path
    gh: FakeGitHub
    config: OrchestratorConfig


@pytest.fixture
def _cross_repo_dead_session(tmp_path: Path, wt_scratch: Path) -> _CrossRepoDeadSession:
    remote, repo_root = _init_bare_remote_and_clone(wt_scratch / "repo")
    _git(
        repo_root,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
    )
    branch = "agent/issue-709"
    info = create_worktree(repo_root, branch, base_ref="origin/main")
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 709, branch, info.path)

    fleet_dir = _make_fleet_dir(tmp_path)
    config = OrchestratorConfig()
    gh = _charlie_work_gh(repo_root)
    gh.issues = [
        {
            "number": 709,
            "title": "job-cannon: docs/devin-orchestration/ ... stale",
            "url": "https://example.test/issues/709",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    gh.prs = []

    return _CrossRepoDeadSession(
        sessions_dir=sessions_dir,
        state_file=state_file,
        fleet_dir=fleet_dir,
        gh=gh,
        config=config,
    )


def test_classify_dead_sessions_cross_repo_hop_escalates_on_first_occurrence(
    _cross_repo_dead_session: _CrossRepoDeadSession,
) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    sessions_dir = _cross_repo_dead_session.sessions_dir
    state_file = _cross_repo_dead_session.state_file
    gh = _cross_repo_dead_session.gh
    config = _cross_repo_dead_session.config

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir,
        state_file,
        gh,
        config,
        write_gate=_wg(state_file),
        fleet_dir_override=str(_cross_repo_dead_session.fleet_dir),
    )

    state = json.loads(state_file.read_text(encoding="utf-8"))
    entry = state["issues"]["709"]

    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "cross_repo_hop"

    assert (709, config.labels.in_progress) in gh.labels_removed
    assert (709, config.labels.ready) not in gh.labels_added

    events = [e for e in state["events"] if e["kind"] == "session_failed_escalated"]
    assert len(events) == 1
    assert events[0]["payload"]["failure_kind"] == "cross_repo_hop"

    assert "cross_repo_hop" in DETERMINISTIC_ESCALATION_FAILURE_KINDS


def test_dispatch_refuses_cross_repo_scoped_issue_via_scope_gate(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import OrchestratorApp

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fleet_dir = _make_fleet_dir(tmp_path)

    fake_gh = _charlie_work_gh(tmp_path)
    fake_gh.prs[0]["state"] = "CLOSED"
    fake_gh.issues[0]["title"] = "job-cannon: fix the docs"
    fake_gh.issues[0]["body"] = "Docs are stale."

    app = OrchestratorApp(
        tmp_path,
        paths,
        config,
        fake_gh,
        fleet_dir_override=str(fleet_dir),
    )

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert 123 in result.data["cross_repo_escalated_issue_numbers"]
    assert result.data["dispatch_results"] == []

    assert (123, config.labels.operator_queue) in fake_gh.labels_added

    state = load_state(paths.state_file)
    escalated_events = [e for e in state["events"] if e["kind"] == "dispatch_cross_repo_escalated"]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["issue_number"] == 123
    assert "cross_repo_scope" in escalated_events[0]["payload"]["reason"]

    assert state["issues"]["123"]["status"] == "escalated"
