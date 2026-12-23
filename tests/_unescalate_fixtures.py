from __future__ import annotations

from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig, PostMortemConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def _events(state, kind: str) -> list[dict]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def _app(tmp_path: Path) -> OrchestratorApp:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    return OrchestratorApp(tmp_path, paths, config, fake_gh)


def _dry_run_app(tmp_path: Path) -> OrchestratorApp:
    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "missing-sessions.db"))
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)


def _stranded_worktree_bed(
    tmp_path: Path, branch: str, *, origin: bool = True
) -> tuple[OrchestratorApp, Path, Path, Path | None]:
    import pytest
    from _worktree_fixtures import _git, _init_bare_remote_and_clone, _init_repo

    from charlie_work.worktree import worktree_path_for_branch

    remote: Path | None = None
    if origin:
        remote, repo = _init_bare_remote_and_clone(tmp_path)
    else:
        repo = tmp_path / "repo"
        _init_repo(repo)
    app = _app(repo)
    wt_path = worktree_path_for_branch(repo, branch, app._layout.worktrees)
    if len(str(wt_path / ".git")) > 240:
        pytest.skip(f"worktree target path too deep for git's internal buffers: {wt_path}")
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", str(wt_path), "-b", branch)
    _git(wt_path, "config", "user.email", "test@example.test")
    _git(wt_path, "config", "user.name", "Test User")
    (wt_path / "work.txt").write_text("stranded work\n", encoding="utf-8")
    _git(wt_path, "add", "work.txt")
    _git(wt_path, "commit", "-m", "stranded local-only commit")
    return app, repo, wt_path, remote


def _stranded_state(branch: str, *, reason: str = "worktree_unsafe_local_commits") -> dict:
    return {
        "issues": {
            "123": {
                "number": 123,
                "status": "escalated",
                "escalation_reason": reason,
                "branch_name": branch,
            }
        }
    }
