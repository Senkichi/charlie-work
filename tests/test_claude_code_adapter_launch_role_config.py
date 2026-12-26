from __future__ import annotations

from pathlib import Path
import pytest

from _claude_adapter_fixtures import (
    _install_fake_create_worktree,
    _install_fake_popen_worker,
)

from charlie_work import claude_code
from charlie_work.config import (
    ClaudeCodeConfig,
    OrchestratorConfig,
    ReviewerRoleConfig,
    WorkerRoleConfig,
)
from charlie_work.claude_code import launch_claude_worker


def test_launch_claude_worker_pins_configured_model_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
    )

    assert record.ok, record.error
    assert "--model" in record.command
    idx = record.command.index("--model")
    assert record.command[idx + 1] == claude_code._DEFAULT_CLAUDE_MODEL


def test_launch_claude_worker_honors_configured_model_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    config = OrchestratorConfig(worker=WorkerRoleConfig(model="claude-opus-4-8"))

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        config=config,
    )

    assert record.ok, record.error
    assert record.command.count("--model") == 1
    idx = record.command.index("--model")
    assert record.command[idx + 1] == "claude-opus-4-8"


def test_launch_claude_worker_model_override_wins_over_worker_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    config = OrchestratorConfig(worker=WorkerRoleConfig(model="claude-sonnet-5"))

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        config=config,
        model_override="kimi-k3",
    )

    assert record.ok, record.error
    assert record.command.count("--model") == 1
    idx = record.command.index("--model")
    assert record.command[idx + 1] == "kimi-k3"
    assert record.command[idx + 1] != "claude-sonnet-5"


def test_launch_claude_worker_empty_worker_model_falls_back_to_claude_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    config = OrchestratorConfig(
        worker=WorkerRoleConfig(harness="claude-code", model=""),
    )

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        config=config,
    )

    assert record.ok, record.error
    assert record.command.count("--model") == 1
    idx = record.command.index("--model")
    assert record.command[idx + 1] == claude_code._DEFAULT_CLAUDE_MODEL


def test_launch_claude_worker_empty_reviewer_model_override_falls_back_to_claude_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    config = OrchestratorConfig(
        worker=WorkerRoleConfig(model="claude-should-not-be-read-either"),
        reviewer=ReviewerRoleConfig(model=""),
    )

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        config=config,
        model_override=config.reviewer.model,
    )

    assert record.ok, record.error
    assert record.command.count("--model") == 1
    idx = record.command.index("--model")
    assert record.command[idx + 1] == claude_code._DEFAULT_CLAUDE_MODEL
    assert record.command[idx + 1] != "claude-should-not-be-read-either"


def test_launch_claude_worker_worker_never_uses_review_effort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    config = OrchestratorConfig(
        claude_code=ClaudeCodeConfig(effort="low"),
        reviewer=ReviewerRoleConfig(effort="high"),
    )

    record = launch_claude_worker(
        43,
        "agent/issue-43-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        config=config,
    )

    assert record.ok, record.error
    assert record.command.count("--effort") == 1
    idx = record.command.index("--effort")
    assert record.command[idx + 1] == "low"


def test_launch_claude_worker_worker_defaults_to_accept_edits_permission_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)

    record = launch_claude_worker(
        502,
        "agent/issue-502-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
    )

    assert record.ok, record.error
    assert "--permission-mode" in record.command
    mode_index = record.command.index("--permission-mode")
    assert record.command[mode_index + 1] == "bypassPermissions"
