from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

import _git_templates
from _devin_shell_fixtures import (
    _FAKE_DEVIN_SLEEP,
    _fake_worktree,
    _install_fake_create_worktree,
    _write_fake_devin,
)
from _worktree_fixtures import _clone_repo, _git, _init_repo

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work.devin_shell import launch_devin_session


@pytest.fixture(scope="module", autouse=True)
def _warm_repo_clone_git_templates(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        base = tmp_path_factory.mktemp("repo-clone-template-warmup")
        remote = base / "remote"
        _init_repo(remote)
        _clone_repo(remote, base / "clone")
        registry = _git_templates._REGISTRY
        if registry.lookup("plain") is None or registry.lookup("clone-of-plain") is None:
            return None
        return _git_templates.env_fingerprint()


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_repo_clone_git_templates_warmed_by_module_setup(
    _warm_repo_clone_git_templates: _git_templates.EnvKey | None, tmp_path: Path
) -> None:
    warmed_env = _warm_repo_clone_git_templates
    assert warmed_env is not None, (
        "module setup did not leave the plain and clone-of-plain templates "
        "registered (warm-up missing or a build fell back to the fresh path)"
    )
    call_env = _git_templates.env_fingerprint()
    assert warmed_env == call_env, (
        "module warm-up ran under a different env fingerprint than the call "
        "phase; its templates can never be looked up"
    )
    registry = _git_templates._REGISTRY
    keys_before = set(registry._templates)
    plain_before = registry.materialized["plain"]
    clone_before = registry.materialized["clone-of-plain"]

    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        remote = tmp_path / "remote"
        _init_repo(remote)
        _clone_repo(remote, tmp_path / "clone")

    assert popen.call_count == 0, (
        "the call phase spawned a process instead of copying the templates"
    )
    assert registry.materialized["plain"] == plain_before + 1
    assert registry.materialized["clone-of-plain"] == clone_before + 1
    assert set(registry._templates) == keys_before, (
        "the call phase built a new template instead of copying the warmed ones"
    )


def test_launch_with_missing_binary_yields_error_record_not_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"

    _install_fake_create_worktree(monkeypatch, tmp_path)

    record = launch_devin_session(
        7,
        "agent/issue-7-x",
        tmp_path / "prompt.md",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(
            "definitely-not-a-real-devin-binary-xyz",
            "--prompt-file",
            "{prompt_path}",
        ),
    )

    assert record.pid is None
    assert record.error is not None
    assert record.issue_number == 7

    sidecar_path = sessions_dir / "issue-7.json"
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["pid"] is None
    assert payload["error"] is not None


def test_launch_devin_session_fetch_failure_yields_error_record_not_exception(
    tmp_path: Path,
) -> None:
    remote_repo = tmp_path / "remote"
    repo_root = tmp_path / "repo"
    _init_repo(remote_repo)
    _clone_repo(remote_repo, repo_root)

    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("do the thing", encoding="utf-8")

    _git(repo_root, "remote", "set-url", "origin", "file:///nonexistent/path")

    record = launch_devin_session(
        142,
        "agent/issue-142-fetch-failure",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        base_ref="",
    )

    assert record.pid is None
    assert record.error is not None
    assert "worktree creation failed" in record.error
    assert "Failed to fetch base ref" in record.error
    assert record.worktree_path == ""

    sidecar_path = sessions_dir / "issue-142.json"
    assert sidecar_path.exists()
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["pid"] is None
    assert payload["error"] is not None
    assert "worktree creation failed" in payload["error"]


def test_launch_render_error_returns_error_record_and_tears_down_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("x", encoding="utf-8")

    worktree_removed = []

    def tracking_remove_worktree(repo_root, worktree_path, *, force=False, branch=None):
        worktree_removed.append(worktree_path)

    monkeypatch.setattr(
        launch_checkout,
        "create_worktree",
        lambda *args, **kwargs: _fake_worktree(tmp_path, "agent/issue-1"),
    )
    monkeypatch.setattr(launch_checkout, "remove_worktree", tracking_remove_worktree)

    record = launch_devin_session(
        1,
        "agent/issue-1",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=("echo", "{unknown_placeholder}"),
    )

    assert record.error is not None
    assert "command template rendering failed" in record.error
    assert record.pid is None

    assert len(worktree_removed) == 1

    sidecar_path = sessions_dir / "issue-1.json"
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["error"] is not None
    assert payload["pid"] is None


def test_launch_failure_then_retry_succeeds(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt text\n", encoding="utf-8")

    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    branch_name = "agent/issue-42-retry"

    record1 = launch_devin_session(
        42,
        branch_name,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=("this-binary-does-not-exist-xyz",),
    )

    assert record1.error is not None
    assert "failed to launch devin" in record1.error

    result = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name not in result.stdout

    script = _write_fake_devin(tmp_path, _FAKE_DEVIN_SLEEP)
    record2 = launch_devin_session(
        42,
        branch_name,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=(sys.executable, str(script), "{prompt_path}"),
    )

    assert record2.error is None
    assert record2.branch == branch_name


def test_rework_launch_failure_preserves_branch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt text\n", encoding="utf-8")

    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    branch_name = "agent/issue-44-rework"

    subprocess.run(
        ["git", "branch", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    result = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name in result.stdout

    record = launch_devin_session(
        44,
        branch_name,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=("this-binary-does-not-exist-xyz",),
        rework=True,
    )

    assert record.error is not None
    assert "failed to launch devin" in record.error

    result = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name in result.stdout

    subprocess.run(
        ["git", "branch", "-D", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
