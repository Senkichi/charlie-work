from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from charlie_work.claude_code import launch_claude_worker
from _claude_adapter_fixtures import _install_fake_create_worktree


def test_default_template_launch_never_resolves_a_real_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _install_fake_create_worktree(monkeypatch, tmp_path)

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=tmp_path / "sessions",
    )

    if shutil.which("claude"):
        assert record.command[0] == sys.executable
        assert "claude" not in Path(record.command[0]).name.lower()
    else:
        assert record.error is not None


def test_explicit_absolute_path_still_resolves_normally(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _install_fake_create_worktree(monkeypatch, tmp_path)

    record = launch_claude_worker(
        42,
        "agent/issue-42-fix",
        "Do the thing.",
        repo_root=repo_root,
        sessions_dir=tmp_path / "sessions",
        command_template=(sys.executable, "-c", "import sys; sys.stdin.read()"),
    )

    assert record.command[0] == sys.executable
    assert record.error is None
