from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import charlie_work.dead_worker_sweep.effects_pr as effects_pr
from _dead_session_fixtures import _write_dead_session_sidecar
from _fakes_github import FakeGitHub
from _local_park_fixtures import (
    _add_worktree_commit,
    _events,
    _git,
    _init_repo,
    _label_names,
    _local_config,
    _run_sweep,
    _seed_dead_dispatched,
    _sessions_dir,
    _wg,
    _write_issue,
)
from _local_park_fixtures import _shallow_wts as _register_shallow_wts  # noqa: F401
from charlie_work.config import (
    ClaudeCodeConfig,
    LabelConfig,
    OrchestratorConfig,
)
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state


def test_backstop_due_labelless_local_orphan_parks(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)

    issue_number = 1971
    branch = "agent/issue-1971-x"
    _add_worktree_commit(repo_root, config, branch)

    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, issue_number, title="fix the flaky test", labels=())
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, issue_number, branch)

    _run_sweep(
        _sessions_dir(tmp_path),
        paths.state_file,
        config,
        gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )

    current = _label_names(gh, issue_number)
    assert labels_cfg.review_ready in current
    assert labels_cfg.operator_queue not in current
    assert labels_cfg.human_needed not in current

    state = load_state(paths.state_file)
    entry = state["issues"][str(issue_number)]
    assert entry["status"] == "open_passive"
    assert "orphan_drift_at" not in entry

    assert len(_events(paths.state_file, "local_work_ready", issue_number)) == 1
    assert _events(paths.state_file, "dead_dispatched_worker_reaped", issue_number) == []


def test_backstop_due_probe_failure_defers_escalation(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)

    issue_number = 1972
    branch = "agent/issue-1972-x"
    worktree_path = _add_worktree_commit(repo_root, config, branch)
    _git(repo_root, "worktree", "remove", "--force", str(worktree_path))

    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, issue_number, title="fix the flaky test", labels=())
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, issue_number, branch)

    sessions_dir = _sessions_dir(tmp_path)

    with patch(
        "charlie_work.local_work_park.branch_diff_result",
        return_value=(None, "git diff main...b: fatal: bad revision"),
    ):
        _run_sweep(
            sessions_dir,
            paths.state_file,
            config,
            gh,
            _wg(paths.state_file),
            tmp_path / "fleet",
            monkeypatch=monkeypatch,
        )

    state = load_state(paths.state_file)
    entry = state["issues"][str(issue_number)]
    assert entry["status"] == "dispatched"
    assert entry.get("orphan_drift_at") is not None
    assert _events(paths.state_file, "dead_dispatched_worker_reaped", issue_number) == []
    assert labels_cfg.review_ready not in _label_names(gh, issue_number)
    drift = _events(paths.state_file, "orphaned_worker_drift", issue_number)
    assert len(drift) == 1
    assert drift[0]["payload"]["reason"] == "dead_dispatched_local_park_deferred"

    _run_sweep(
        sessions_dir,
        paths.state_file,
        config,
        gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )
    state = load_state(paths.state_file)
    assert state["issues"][str(issue_number)]["status"] == "open_passive"
    assert labels_cfg.review_ready in _label_names(gh, issue_number)
    assert _events(paths.state_file, "dead_dispatched_worker_reaped", issue_number) == []


def test_backstop_due_park_label_failure_defers_escalation(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)

    issue_number = 1973
    branch = "agent/issue-1973-x"
    _add_worktree_commit(repo_root, config, branch)

    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, issue_number, title="fix the flaky test", labels=())

    class _FlakyLabelLocalGitHub(LocalFileGitHub):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(**kwargs)
            self.fail_labels = True

        def add_issue_label(self, number: int, label: str) -> bool:
            if self.fail_labels:
                return False
            return super().add_issue_label(number, label)

        def remove_issue_label(self, number: int, label: str) -> bool:
            if self.fail_labels:
                return False
            return super().remove_issue_label(number, label)

    gh = _FlakyLabelLocalGitHub(repo_root=repo_root, issues_dir=issues_dir)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, issue_number, branch)

    sessions_dir = _sessions_dir(tmp_path)

    _run_sweep(
        sessions_dir,
        paths.state_file,
        config,
        gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )

    state = load_state(paths.state_file)
    entry = state["issues"][str(issue_number)]
    assert entry["status"] == "dispatched"
    assert entry.get("orphan_drift_at") is not None
    assert _events(paths.state_file, "dead_dispatched_worker_reaped", issue_number) == []
    assert labels_cfg.review_ready not in _label_names(gh, issue_number)
    assert labels_cfg.operator_queue not in _label_names(gh, issue_number)

    gh.fail_labels = False
    _run_sweep(
        sessions_dir,
        paths.state_file,
        config,
        gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )
    state = load_state(paths.state_file)
    assert state["issues"][str(issue_number)]["status"] == "open_passive"
    assert labels_cfg.review_ready in _label_names(gh, issue_number)


def test_backstop_due_no_branch_ref_still_escalates(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)

    issue_number = 1974
    branch = "agent/issue-1974-x"

    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, issue_number, title="fix the flaky test", labels=())
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, issue_number, branch)

    _run_sweep(
        _sessions_dir(tmp_path),
        paths.state_file,
        config,
        gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )

    state = load_state(paths.state_file)
    entry = state["issues"][str(issue_number)]
    assert entry["status"] == "escalated"
    assert entry.get("escalation_reason") == "dead_dispatched_worker_reap"
    assert labels_cfg.operator_queue in _label_names(gh, issue_number)
    assert len(_events(paths.state_file, "dead_dispatched_worker_reaped", issue_number)) == 1
    assert _events(paths.state_file, "local_work_ready", issue_number) == []


def test_backstop_due_pr_backend_still_escalates(
    tmp_path: Path, shallow_wts: Path, monkeypatch
) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = OrchestratorConfig(claude_code=ClaudeCodeConfig(worktrees_dir=str(shallow_wts)))

    issue_number = 1975
    branch = "agent/issue-1975-x"
    _add_worktree_commit(repo_root, config, branch)

    class _RepoRootGitHub(FakeGitHub):
        def __init__(self, repo: Path) -> None:
            super().__init__()
            self.repo_root = repo

    fake_gh = _RepoRootGitHub(repo_root)
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": "fix the flaky test",
            "url": "https://example.test/issues/1975",
            "body": "",
            "labels": [],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, issue_number, branch)

    _run_sweep(
        _sessions_dir(tmp_path),
        paths.state_file,
        config,
        fake_gh,
        _wg(paths.state_file),
        tmp_path / "fleet",
        monkeypatch=monkeypatch,
    )

    state = load_state(paths.state_file)
    entry = state["issues"][str(issue_number)]
    assert entry["status"] == "escalated"
    assert entry.get("escalation_reason") == "dead_dispatched_worker_reap"
    assert (issue_number, labels_cfg.operator_queue) in fake_gh.labels_added
    assert _events(paths.state_file, "local_work_ready", issue_number) == []


def test_dead_session_reap_parks_labelless_local_work(tmp_path: Path, shallow_wts: Path) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)

    issue_number = 1976
    branch = "agent/issue-1976-x"
    worktree_path = _add_worktree_commit(repo_root, config, branch)

    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(issues_dir, issue_number, title="fix the flaky test", labels=(labels_cfg.ready,))
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {str(issue_number): {"status": "dispatched"}},
                "prs": {},
                "events": [],
            }
        ),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    _write_dead_session_sidecar(sessions_dir, issue_number, branch, worktree_path)

    from charlie_work.workflow import (
        _classify_dead_sessions_and_update_throttle_state,
    )

    with patch.object(effects_pr, "push_branch") as push_mock:
        push_mock.side_effect = AssertionError(
            "push_branch must not be called for a no-PR backend"
        )
        _classify_dead_sessions_and_update_throttle_state(
            sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
        )

    current = _label_names(gh, issue_number)
    assert labels_cfg.review_ready in current
    assert labels_cfg.operator_queue not in current
    state = load_state(state_file)
    assert state["issues"][str(issue_number)]["status"] == "open_passive"
    assert len(_events(state_file, "local_work_ready", issue_number)) == 1


def test_dead_session_reap_terminal_label_not_reparked(tmp_path: Path, shallow_wts: Path) -> None:
    labels_cfg = LabelConfig()
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)

    issue_number = 1977
    branch = "agent/issue-1977-x"
    worktree_path = _add_worktree_commit(repo_root, config, branch)

    issues_dir = repo_root / config.local_issues.issues_dir
    _write_issue(
        issues_dir,
        issue_number,
        title="fix the flaky test",
        labels=(labels_cfg.done,),
    )
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {str(issue_number): {"status": "dispatched"}},
                "prs": {},
                "events": [],
            }
        ),
        encoding="utf-8",
    )

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    _write_dead_session_sidecar(sessions_dir, issue_number, branch, worktree_path)

    from charlie_work.workflow import (
        _classify_dead_sessions_and_update_throttle_state,
    )

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    current = _label_names(gh, issue_number)
    assert labels_cfg.done in current
    assert labels_cfg.review_ready not in current
    assert _events(state_file, "local_work_ready", issue_number) == []
