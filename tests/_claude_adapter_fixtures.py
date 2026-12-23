from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from _adapter_launch_fixtures import (  # noqa: F401 (deliberate re-export)
    _fake_worktree,
    _fake_worktree_with_venv,
    _install_fake_create_worktree,
)


def _install_fake_popen_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    from charlie_work import claude_code

    def fake_popen_worker(command, *args, **kwargs):
        return SimpleNamespace(pid=4242, returncode=0, poll=lambda: 0)

    monkeypatch.setattr(claude_code, "popen_worker", fake_popen_worker)


def _fake_claude_script(tmp_path: Path) -> tuple[str, ...]:
    script_path = tmp_path / "fake_claude.py"
    script_path.write_text(
        textwrap.dedent(
            """
            import sys
            from pathlib import Path

            data = sys.stdin.read()
            Path("worker-ran.txt").write_text(data, encoding="utf-8")
            print("ok")
            """
        ),
        encoding="utf-8",
    )
    return (sys.executable, str(script_path))


def _init_real_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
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
    subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True, capture_output=True
    )


def _repo_head_sha(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()
