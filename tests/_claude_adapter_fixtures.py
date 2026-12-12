"""Shared fixtures/helpers for the claude-code adapter test modules.

The checkout-phase fakes live in ``tests/_adapter_launch_fixtures.py`` and are
re-exported here so the seam-named adapter test modules keep their existing
imports. The remaining helpers are shared launch argv/repository scaffolding
under the ``tests/_*.py`` hoisted-fixture convention sanctioned by
``tests/test_zero_cross_test_import_guard.py``.
"""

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
    """Fake ``claude_code.popen_worker`` so a launch never spawns a real process.

    For tests that assert only on the rendered argv (issue #2922). Left real,
    the spawn seam makes such a test's cost and behavior depend on whether the
    host has the ``claude`` CLI: where it is installed, the conftest guard
    swaps argv[0] for ``sys.executable`` and a live interpreter starts; where
    it is not (every CI runner), ``Popen`` fails and ``launch_claude_worker``
    runs its failure teardown -- four ``git worktree``/``git branch``
    subprocesses against a non-repo directory, ~10x the call time -- and still
    returns a record whose ``command`` passes the same assertions. Pair this
    with ``assert record.ok`` so a launch that never reached the spawn seam
    cannot pass.

    The fake process reports an immediate clean exit (``poll() == 0``) so the
    terminal-status watcher thread ends at once instead of polling forever.
    Opt-in: modules that exercise a real spawn (``_fake_claude_script``) do not
    call it.
    """
    from charlie_work import claude_code

    def fake_popen_worker(command, *args, **kwargs):
        return SimpleNamespace(pid=4242, returncode=0, poll=lambda: 0)

    monkeypatch.setattr(claude_code, "popen_worker", fake_popen_worker)


def _fake_claude_script(tmp_path: Path) -> tuple[str, ...]:
    """A Python script standing in for the `claude` binary: reads stdin (the
    prompt), writes a marker file next to cwd, and exits 0."""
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
