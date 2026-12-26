"""Shared fakes/helpers for the devin-shell adapter test modules.

Hoisted verbatim out of ``tests/test_devin_shell.py`` (issue #1542, Track-1
pilot) when that module was split into seam-named siblings -- the
``tests/_*.py`` hoisted-fixture convention is the sanctioned import target
for shared test helpers (see ``tests/test_zero_cross_test_import_guard.py``).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from _adapter_launch_fixtures import (  # noqa: F401 (deliberate re-export)
    _fake_worktree,
    _fake_worktree_with_venv,
    _install_fake_create_worktree,
)

from charlie_work import devin_shell

# A tiny fake "devin" CLI: writes its argv to stdout and exits 0. Launched via
# sys.executable to dodge PATH entirely (mirrors the sys.executable fake-binary
# pattern in tests/test_charlie_work.py).
_FAKE_DEVIN_SLEEP = """
import sys, time
sys.stdout.write("fake-devin argv=" + " ".join(sys.argv[1:]) + "\\n")
sys.stdout.flush()
time.sleep(0.2)
"""

_FAKE_DEVIN_VERSION = """
import sys
print("devin-fake 0.0.1")
sys.exit(0)
"""


def _write_fake_devin(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_devin.py"
    script.write_text(body, encoding="utf-8")
    return script


def _install_fake_popen_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake ``devin_shell.popen_worker`` so a launch never spawns a real process.

    For tests that assert only on what ``launch_devin_session`` hands to
    ``create_worktree`` (issue #2950). Left real, the spawn seam makes such a
    test's cost and behavior depend on whether the host has the ``devin`` CLI:
    where it is installed, ``Popen`` resolves the bare ``devin`` from PATH and
    starts a REAL Devin session against a prompt file that does not exist (the
    conftest ``_no_real_cli_binaries`` guard covers only ``claude_code``); where
    it is not (every CI runner), ``Popen`` fails and ``launch_devin_session``
    runs its failure teardown -- ``remove_worktree``, i.e. up to four real
    ``git worktree``/``git branch`` subprocesses per launch against a non-repo
    directory, ~10x the call time -- and still returns a record the test's
    assertions accept. Pair this with an assertion that ``record.error is None``
    so a launch that never reached the spawn seam cannot pass.

    The fake process reports an immediate clean exit (``poll() == 0``) so the
    terminal-status watcher thread ends at once instead of polling forever.
    Opt-in: modules that exercise a real spawn (``_write_fake_devin``) do not
    call it.
    """

    def fake_popen_worker(command, *args, **kwargs):
        return SimpleNamespace(pid=4242, returncode=0, poll=lambda: 0)

    monkeypatch.setattr(devin_shell, "popen_worker", fake_popen_worker)


def _init_repo(repo_root: Path) -> None:
    """Create a minimal git repo at ``repo_root`` for worktree tests."""
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main"], cwd=repo_root, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=repo_root, check=True, capture_output=True
    )
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True, capture_output=True
    )


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _make_session_sidecar(sessions_dir: Path, issue_number: int, log_path: Path) -> Path:
    """Write a minimal session sidecar for failure-classification tests."""
    sidecar_path = sessions_dir / f"issue-{issue_number}.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": issue_number,
                "branch": f"agent/issue-{issue_number}",
                "worktree_path": "/tmp/wt",
                "prompt_path": "p.md",
                "command": ["devin", "--print"],
                "pid": 1234,
                "started_at": "2026-01-01T00:00:00Z",
                "log_path": str(log_path),
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    return sidecar_path
