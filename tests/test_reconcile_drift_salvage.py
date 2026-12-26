from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _reconcile_fixtures import FakeGitHub, _issue, _setup_completed_worktree
from _worktree_fixtures import _git, _init_bare_remote_and_clone
from charlie_work.config import OrchestratorConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.instrumentation import close_db
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def _write_dead_session_sidecar(
    sessions_dir: Path, issue_number: int, branch: str, worktree_path: Path
) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    record = SessionRecord(
        issue_number=issue_number,
        branch=branch,
        worktree_path=str(worktree_path),
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(sessions_dir / f"issue-{issue_number}.log"),
        error=None,
    )
    sidecar_path = sessions_dir / f"issue-{issue_number}.json"
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    (sessions_dir / f"issue-{issue_number}.claude.json").unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _close_events_db(tmp_path: Path) -> Iterator[None]:
    yield
    close_db(tmp_path / ".var" / "charlie-work" / "state.json")


@pytest.fixture
def _dead_salvage_session() -> Iterator[tuple[Path, Path, int, str]]:
    local = os.environ.get("LOCALAPPDATA")
    staging_root = Path(local) / "Temp" if local else Path(tempfile.gettempdir())
    staging_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="cw-1475-", dir=staging_root))
    try:
        remote, repo_root = _init_bare_remote_and_clone(staging)
        issue_number = 1475
        worktree_path, branch = _setup_completed_worktree(repo_root, issue_number)
        sessions_dir = repo_root / ".var" / "charlie-work" / "dispatches" / "sessions"
        _write_dead_session_sidecar(sessions_dir, issue_number, branch, worktree_path)
        yield remote, repo_root, issue_number, branch
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _session_files(sessions_dir: Path) -> dict[str, bytes]:
    return {
        path.relative_to(sessions_dir).as_posix(): path.read_bytes()
        for path in sorted(sessions_dir.rglob("*"))
        if path.is_file()
    }


def test_reconcile_dry_run_never_reaches_salvage_push_branch(
    _dead_salvage_session: tuple[Path, Path, int, str],
) -> None:
    remote, repo_root, issue_number, branch = _dead_salvage_session
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(issue_number, [config.labels.in_progress])],
        repo_root=repo_root,
        pr_create_return=1475,
    )
    sessions_dir = repo_root / ".var" / "charlie-work" / "dispatches" / "sessions"
    files_before = _session_files(sessions_dir)

    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh, dry_run=True)
    result = app.reconcile(fix=True)

    assert result.ok is True
    assert _session_files(sessions_dir) == files_before
    assert gh.prs_created == []
    assert gh.labels_added == []
    assert gh.labels_removed == []
    assert branch not in _git(remote, "show-ref").stdout
