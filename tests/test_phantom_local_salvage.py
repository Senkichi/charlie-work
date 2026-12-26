from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _fakes_github import FakeGitHub
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work.config import OrchestratorConfig, WorkerRoleConfig, load_config
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.state import PASSIVE_OPEN_STATUS, load_state, save_state
from charlie_work.worktree import worktree_path_for_branch
from charlie_work.workflow import OrchestratorApp


ISSUE_NUMBER = 12


def _git(repo_root: Path, *args: str, cwd: Path | None = None) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd or repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "init", "--initial-branch=main")
    _git(repo_root, "config", "core.longpaths", "true")
    _git(
        repo_root,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "--allow-empty",
        "-m",
        "chore: seed",
    )


def _write_issue(issues_dir: Path, number: int, *, labels: tuple[str, ...]) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    labels_yaml = "[" + ", ".join(labels) + "]"
    path = issues_dir / f"{number:03d}_2026-09-17_fix-search.md"
    path.write_text(
        "---\n"
        'title: "Fix search"\n'
        "state: open\n"
        f"labels: {labels_yaml}\n"
        'created: "2026-09-17"\n'
        'author: "test"\n'
        "---\n"
        "Body text.\n",
        encoding="utf-8",
    )
    return path


def _local_config(repo_root: Path, worktrees_dir: Path) -> OrchestratorConfig:
    config_file = repo_root / "orchestrator.config.yaml"
    config_file.write_text(
        "local_issues:\n"
        "  enabled: true\n"
        "worker:\n"
        '  harness: "claude-code"\n'
        "claude_code:\n"
        f'  worktrees_dir: "{worktrees_dir.as_posix()}"\n',
        encoding="utf-8",
    )
    return load_config(config_file)


@pytest.fixture
def shallow_wts(tmp_path: Path) -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="cwwt2262-"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _add_worktree_commit(repo_root: Path, config: OrchestratorConfig, branch: str) -> Path:
    worktrees_dir = resolved_layout(config, repo_root).worktrees
    worktree_path = worktree_path_for_branch(repo_root, branch, worktrees_dir)
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "worktree", "add", "-b", branch, str(worktree_path))
    (worktree_path / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(repo_root, "add", "feature.txt", cwd=worktree_path)
    _git(
        repo_root,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-m",
        "feat: work",
        cwd=worktree_path,
    )
    return worktree_path


def _seed_dead_dispatched(state_file: Path, issue_number: int, branch: str) -> None:
    state = load_state(state_file)
    state["issues"][str(issue_number)] = {
        "number": issue_number,
        "status": "dispatched",
        "branch_name": branch,
        "worker_pid": 424242,
        "worker_process_start_time": 1700000000.0,
        "dispatched_at": "2026-09-17T00:00:00Z",
        "title": "Fix search",
    }
    save_state(state_file, state)


def _write_dead_sidecar(
    sessions_dir: Path, issue_number: int, branch: str, worktree_path: Path
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    sidecar_path = sessions_dir / f"issue-{issue_number}.claude.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": issue_number,
                "branch": branch,
                "worktree_path": str(worktree_path),
                "prompt_path": "",
                "command": ["claude", "-p"],
                "pid": 424242,
                "started_at": (datetime.now(UTC) - timedelta(hours=1)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "log_path": "",
                "error": "probe_error",
                "failure_kind": "live_worker_redispatch_averted",
                "process_start_time": 1700000000.0,
                "session_id": f"test-session-{issue_number}",
            }
        ),
        encoding="utf-8",
    )
    return sidecar_path


def _phantom_launch(worktree_path: Path) -> object:
    def _fake_launch(issue_number, branch, prompt_text, **kwargs):
        return ClaudeWorkerRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree_path),
            prompt_path=str(worktree_path / ".orchestrator-prompt.md"),
            command=("claude", "-p"),
            pid=424242,
            started_at="2026-09-17T00:00:00Z",
            log_path="",
            error="probe_error",
            failure_kind="live_worker_redispatch_averted",
            process_start_time=1700000000.0,
        )

    return _fake_launch


def _patch_dead_pids(monkeypatch, fake_host) -> None:
    fake_host(probe=FakeProcessProbe())


def _label_names(gh: LocalFileGitHub, issue_number: int) -> set[str]:
    return {entry["name"] for entry in gh.issue_view(issue_number)["labels"]}


def _events(state_file: Path, kind: str, issue_number: int | None = None):
    state = load_state(state_file)
    return [
        event
        for event in state.get("events", [])
        if event.get("kind") == kind
        and (issue_number is None or event.get("payload", {}).get("issue_number") == issue_number)
    ]


def test_phantom_parks_committed_local_work(
    tmp_path: Path, shallow_wts: Path, monkeypatch, fake_host
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)
    issues_dir = repo_root / "issues"
    branch = f"agent/issue-{ISSUE_NUMBER}-fix-search"
    worktree_path = _add_worktree_commit(repo_root, config, branch)

    _write_issue(issues_dir, ISSUE_NUMBER, labels=("automated-ready",))
    gh = LocalFileGitHub(repo_root, issues_dir)

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    sidecar_path = _write_dead_sidecar(sessions_dir, ISSUE_NUMBER, branch, worktree_path)
    _seed_dead_dispatched(paths.state_file, ISSUE_NUMBER, branch)

    monkeypatch.setattr(
        "charlie_work.claude_code.launch_claude_worker", _phantom_launch(worktree_path)
    )
    _patch_dead_pids(monkeypatch, fake_host)

    app = OrchestratorApp(repo_root, paths, config, gh)
    result = app.dispatch(limit=1)

    assert result.data["phantom_live_worker_count"] == 1, repr(result.data)

    labels = _label_names(gh, ISSUE_NUMBER)
    assert "agent:review-ready" in labels
    assert "agent:in-progress" not in labels

    state = load_state(paths.state_file)
    entry = state["issues"][str(ISSUE_NUMBER)]
    assert entry["status"] == PASSIVE_OPEN_STATUS
    assert "worker_pid" not in entry

    assert not sidecar_path.exists()

    assert _events(paths.state_file, "local_work_ready", ISSUE_NUMBER)
    salvaged = _events(paths.state_file, "session_failed_relabeled", ISSUE_NUMBER)
    assert [e["payload"]["reason"] for e in salvaged] == ["phantom_live_worker_commits_salvaged"]
    assert not _events(paths.state_file, "worktree_local_commits_archived")

    result2 = app.dispatch(limit=1)
    assert result2.data["attempted_count"] == 0


def test_phantom_parks_committed_local_work_without_sidecar(
    tmp_path: Path, shallow_wts: Path, monkeypatch, fake_host
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)
    issues_dir = repo_root / "issues"
    branch = f"agent/issue-{ISSUE_NUMBER}-fix-search"
    worktree_path = _add_worktree_commit(repo_root, config, branch)
    _git(repo_root, "worktree", "remove", "--force", str(worktree_path))

    _write_issue(issues_dir, ISSUE_NUMBER, labels=("automated-ready",))
    gh = LocalFileGitHub(repo_root, issues_dir)

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, ISSUE_NUMBER, branch)

    monkeypatch.setattr(
        "charlie_work.claude_code.launch_claude_worker",
        _phantom_launch(tmp_path / "wt"),
    )
    _patch_dead_pids(monkeypatch, fake_host)

    app = OrchestratorApp(repo_root, paths, config, gh)
    result = app.dispatch(limit=1)

    assert result.data["phantom_live_worker_count"] == 1, repr(result.data)
    labels = _label_names(gh, ISSUE_NUMBER)
    assert "agent:review-ready" in labels

    state = load_state(paths.state_file)
    assert state["issues"][str(ISSUE_NUMBER)]["status"] == PASSIVE_OPEN_STATUS
    assert _events(paths.state_file, "local_work_ready", ISSUE_NUMBER)
    assert not _events(paths.state_file, "worktree_local_commits_archived")

    result2 = app.dispatch(limit=1)
    assert result2.data["attempted_count"] == 0


def test_phantom_no_commits_still_requeues(
    tmp_path: Path, shallow_wts: Path, monkeypatch, fake_host
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)
    issues_dir = repo_root / "issues"
    branch = f"agent/issue-{ISSUE_NUMBER}-fix-search"
    worktrees_dir = resolved_layout(config, repo_root).worktrees
    worktree_path = worktree_path_for_branch(repo_root, branch, worktrees_dir)
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "worktree", "add", "-b", branch, str(worktree_path))

    _write_issue(issues_dir, ISSUE_NUMBER, labels=("automated-ready",))
    gh = LocalFileGitHub(repo_root, issues_dir)

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    sidecar_path = _write_dead_sidecar(sessions_dir, ISSUE_NUMBER, branch, worktree_path)
    _seed_dead_dispatched(paths.state_file, ISSUE_NUMBER, branch)

    monkeypatch.setattr(
        "charlie_work.claude_code.launch_claude_worker", _phantom_launch(worktree_path)
    )
    _patch_dead_pids(monkeypatch, fake_host)

    app = OrchestratorApp(repo_root, paths, config, gh)
    result = app.dispatch(limit=1)

    assert result.data["phantom_live_worker_count"] == 1, repr(result.data)
    assert not sidecar_path.exists()

    state = load_state(paths.state_file)
    assert state["issues"][str(ISSUE_NUMBER)]["status"] == "dispatch_failed"

    labels = _label_names(gh, ISSUE_NUMBER)
    assert "agent:review-ready" not in labels
    relabeled = _events(paths.state_file, "session_failed_relabeled", ISSUE_NUMBER)
    assert [e["payload"]["reason"] for e in relabeled] == ["phantom_live_worker_pid_dead"]
    assert not _events(paths.state_file, "local_work_ready")
    assert not _events(paths.state_file, "worktree_local_commits_archived")

    result2 = app.dispatch(limit=1)
    assert result2.data["attempted_count"] == 1


def test_phantom_pr_capable_backend_routes_through_attempt_salvage(
    tmp_path: Path, shallow_wts: Path, monkeypatch, fake_host
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = OrchestratorConfig(worker=WorkerRoleConfig(harness="claude-code"))
    branch = "agent/issue-123-fix-search"
    worktree_path = _add_worktree_commit(repo_root, config, branch)
    _git(repo_root, "worktree", "remove", "--force", str(worktree_path))

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, 123, branch)

    fake_gh = FakeGitHub()
    fake_gh.pr_list = lambda: []

    salvage_calls: list[dict] = []

    def _spy_salvage(**kwargs):
        salvage_calls.append(kwargs)
        return True, None

    monkeypatch.setattr("charlie_work.workflow._attempt_salvage", _spy_salvage)
    monkeypatch.setattr(
        "charlie_work.claude_code.launch_claude_worker",
        _phantom_launch(tmp_path / "wt"),
    )
    _patch_dead_pids(monkeypatch, fake_host)

    app = OrchestratorApp(repo_root, paths, config, fake_gh)
    result = app.dispatch(limit=1)

    assert result.data["phantom_live_worker_count"] == 1, repr(result.data)
    assert len(salvage_calls) == 1
    assert salvage_calls[0]["branch"] == branch
    assert salvage_calls[0]["issue_number"] == 123

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == PASSIVE_OPEN_STATUS
    salvaged = _events(paths.state_file, "session_failed_relabeled", 123)
    assert [e["payload"]["reason"] for e in salvaged] == ["phantom_live_worker_commits_salvaged"]


def test_phantom_salvage_failure_defers_without_requeue(
    tmp_path: Path, shallow_wts: Path, monkeypatch, fake_host
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    config = _local_config(repo_root, shallow_wts)
    issues_dir = repo_root / "issues"
    branch = f"agent/issue-{ISSUE_NUMBER}-fix-search"
    worktree_path = _add_worktree_commit(repo_root, config, branch)
    _git(repo_root, "worktree", "remove", "--force", str(worktree_path))

    _write_issue(issues_dir, ISSUE_NUMBER, labels=("automated-ready",))

    class FailingLabelGitHub(LocalFileGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            if label == "agent:review-ready":
                return False
            return super().add_issue_label(number, label)

    gh = FailingLabelGitHub(repo_root, issues_dir)

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    _seed_dead_dispatched(paths.state_file, ISSUE_NUMBER, branch)

    monkeypatch.setattr(
        "charlie_work.claude_code.launch_claude_worker",
        _phantom_launch(tmp_path / "wt"),
    )
    _patch_dead_pids(monkeypatch, fake_host)

    app = OrchestratorApp(repo_root, paths, config, gh)
    result = app.dispatch(limit=1)

    assert result.data["phantom_live_worker_count"] == 1, repr(result.data)

    state = load_state(paths.state_file)
    entry = state["issues"][str(ISSUE_NUMBER)]
    assert entry["status"] == "dispatched"
    labels = _label_names(gh, ISSUE_NUMBER)
    assert "agent:review-ready" not in labels
    assert "automated-ready" not in labels
    deferred = _events(paths.state_file, "session_failed_relabeled", ISSUE_NUMBER)
    assert [e["payload"]["reason"] for e in deferred] == ["phantom_live_worker_salvage_deferred"]
    ready_events = _events(paths.state_file, "local_work_ready", ISSUE_NUMBER)
    assert all(e["payload"].get("label_write_ok") is False for e in ready_events)
    assert not _events(paths.state_file, "worktree_local_commits_archived")

    result2 = app.dispatch(limit=1)
    assert result2.data["attempted_count"] == 0
