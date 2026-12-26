from __future__ import annotations

import json
from pathlib import Path

import pytest

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work.adapters import AdapterSettings, SessionRequest, dispatch_sessions
from charlie_work.config import DETERMINISTIC_ESCALATION_FAILURE_KINDS
from charlie_work.worktree import ReworkBranchConflictError, WorktreeUnsafeError


def _make_request(tmp_path: Path, issue_number: int, *, rework: bool = True) -> SessionRequest:
    prompt_path = tmp_path / f"prompt-{issue_number}.md"
    prompt_path.write_text(f"Fix issue #{issue_number}", encoding="utf-8")
    return SessionRequest(
        issue_number=issue_number,
        issue_title=f"issue {issue_number}",
        prompt_path=prompt_path,
        branch_name=f"agent/issue-{issue_number}-conflict",
        rework=rework,
    )


def _fake_create_worktree_raising(exc_factory):
    def fake_create_worktree(
        repo_root,
        branch,
        *,
        base_ref="HEAD",
        worktrees_dir=None,
        venv_source=None,
        materialize_dirs=(),
        rework=False,
        recovery=None,
        issue_number=None,
        config=None,
        sessions_dir=None,
    ):
        raise exc_factory()

    return fake_create_worktree


def _conflict_error() -> ReworkBranchConflictError:
    return ReworkBranchConflictError(
        worktree_path=Path("/worktrees/agent-issue-533-conflict"),
        branch="agent/issue-533-conflict",
        base_ref="origin/main",
        conflicted_paths=("src/charlie_work/workflow.py",),
    )


def test_dispatch_sessions_claude_code_propagates_rework_branch_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        launch_checkout, "create_worktree", _fake_create_worktree_raising(_conflict_error)
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    request = _make_request(tmp_path, 533)
    settings = AdapterSettings(adapter="claude-code", sessions_dir=tmp_path / "sessions")

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        [request],
    )

    assert len(results) == 1
    result = results[0]
    assert result.ok is False
    assert result.issue_number == 533
    assert result.failure_kind == "rework_branch_conflict"
    assert result.failure_kind in DETERMINISTIC_ESCALATION_FAILURE_KINDS

    on_disk = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert on_disk["results"][0]["failure_kind"] == "rework_branch_conflict"


def test_dispatch_sessions_claude_code_propagates_worktree_unsafe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _unsafe_error() -> WorktreeUnsafeError:
        return WorktreeUnsafeError("worktree has uncommitted modifications")

    monkeypatch.setattr(
        launch_checkout, "create_worktree", _fake_create_worktree_raising(_unsafe_error)
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    request = _make_request(tmp_path, 601, rework=False)
    settings = AdapterSettings(adapter="claude-code", sessions_dir=tmp_path / "sessions")

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        [request],
    )

    assert results[0].ok is False
    assert results[0].failure_kind == "worktree_unsafe_shim_dirt"


def test_dispatch_sessions_devin_shell_propagates_worktree_unsafe_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.config import DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS

    def _unsafe_error() -> WorktreeUnsafeError:
        return WorktreeUnsafeError("worktree has local commits not on remote branch")

    monkeypatch.setattr(
        launch_checkout, "create_worktree", _fake_create_worktree_raising(_unsafe_error)
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    request = _make_request(tmp_path, 602, rework=False)
    settings = AdapterSettings(adapter="devin-shell", sessions_dir=tmp_path / "sessions")

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        [request],
    )

    assert results[0].ok is False
    assert results[0].failure_kind == "worktree_unsafe_local_commits"
    assert results[0].failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS

    on_disk = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert on_disk["results"][0]["failure_kind"] == "worktree_unsafe_local_commits"


def test_dispatch_sessions_devin_shell_propagates_rework_branch_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        launch_checkout, "create_worktree", _fake_create_worktree_raising(_conflict_error)
    )

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    request = _make_request(tmp_path, 533)
    settings = AdapterSettings(adapter="devin-shell", sessions_dir=tmp_path / "sessions")

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        [request],
    )

    assert results[0].ok is False
    assert results[0].failure_kind == "rework_branch_conflict"


def test_dispatch_sessions_preserves_per_request_failure_kind_in_mixed_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_create_worktree = launch_checkout.create_worktree

    def selective_create_worktree(repo_root, branch, **kwargs):
        if kwargs.get("issue_number") == 533:
            raise _conflict_error()
        return real_create_worktree(repo_root, branch, **kwargs)

    monkeypatch.setattr(launch_checkout, "create_worktree", selective_create_worktree)

    import subprocess

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main"], cwd=repo_root, check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t.com",
            "-c",
            "user.name=t",
            "commit",
            "--allow-empty",
            "-m",
            "x",
        ],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    failing_request = _make_request(tmp_path, 533)
    healthy_request = _make_request(tmp_path, 700, rework=False)
    settings = AdapterSettings(
        adapter="claude-code",
        sessions_dir=tmp_path / "sessions",
        worktrees_dir=tmp_path / "worktrees",
        base_ref="HEAD",
        claude_command=("python", "-c", "print('ok')"),
    )

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        [failing_request, healthy_request],
    )

    by_issue = {r.issue_number: r for r in results}
    assert by_issue[533].ok is False
    assert by_issue[533].failure_kind == "rework_branch_conflict"
    assert by_issue[700].failure_kind is None
