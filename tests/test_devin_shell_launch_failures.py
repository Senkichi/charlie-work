"""Failure-path tests for ``devin_shell.launch_devin_session``.

Split out of ``tests/test_devin_shell_launch.py`` (itself split out of
``tests/test_devin_shell.py``, issue #1542, Track-1 pilot): the
error-record paths -- missing binary, worktree-creation failure,
foreign-writer error, fetch failure, and render error -- plus
failure-then-retry branch cleanup and rework-launch failure branch
preservation.
"""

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
from charlie_work.worktree import WorktreeForeignWriterError


@pytest.fixture(scope="module", autouse=True)
def _warm_repo_clone_git_templates(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    """HS-CW-4: charge the ``plain`` and ``clone-of-plain`` git-template cold builds to module setup.

    ``test_launch_devin_session_fetch_failure_yields_error_record_not_exception``
    is this module's only ``_init_repo`` / ``_clone_repo`` consumer (via
    ``_git_templates``), so when the module runs first in a worker process its
    ``call`` phase absorbs both templates' once-per-process ``git`` boots --
    the five-spawn ``init``/``config``/``commit`` ``plain`` build plus the
    three-spawn ``clone``/``config`` ``clone-of-plain`` build, ~0.9 s at the
    ~113 ms/spawn the Windows CI host pays -- instead of the ~40 ms copies.
    The ledger flagged the test at 2.0x baseline (issue #3303); the first
    flagged SHA touches an unrelated guard test, so this is the cold share of
    the sample window landing on this test, not a change to the code path
    (same mechanism as #2565, #2577, #2968, #3018). Materializing one scratch
    remote + clone pair here keeps the same transition in the ``setup`` phase
    column, where resource acquisition belongs; when the templates are
    already warm the warmup is two additional ~10 ms copies.

    ``TemplateRegistry`` keys templates by ``(shape, env_fingerprint())``, and
    the fingerprint includes every ``GIT_*`` variable except
    ``GIT_CEILING_DIRECTORIES``. The function-scoped autouse
    ``conftest._isolate_git_env`` sets the
    ``GIT_CONFIG_COUNT/KEY_0/VALUE_0`` trio *after* this module fixture runs,
    so a warm-up without it would register templates under a fingerprint the
    call phase never looks up and the builds would still land in the test.
    The trio is therefore applied through ``_git_templates.GIT_CONFIG_ENV`` --
    the mapping conftest itself reads, so the two cannot drift -- in a
    ``MonkeyPatch`` context.

    Returns the fingerprint under which both templates are *verifiably
    registered* when setup ends, not the one merely assumed: ``None`` under
    ``CI_FLEET_TEST_REUSE=off`` (no registry to warm) or when either build
    fell back to the fresh path, so the pin test cannot pass on a warm-up
    that built nothing.
    """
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
    """Issue #3303 regression pin: the ``plain`` and ``clone-of-plain``
    templates are built at module setup, under the fingerprint the ``call``
    phase looks up, so no test in this module pays the cold builds.

    Three independent ways for that to break, each caught here:

    * the warm-up is missing or one of its builds fell back to the fresh
      path -- the fixture returns ``None`` (it only returns a fingerprint
      once both ``lookup`` calls hit), so this is checked even when an
      earlier test in the module already built the templates;
    * the warm-up runs under a different environment than a test does (the
      ``GIT_CONFIG_*`` trio ``conftest._isolate_git_env`` injects per test) --
      the fingerprints differ and the templates can never be looked up;
    * the ``call`` phase builds or spawns anyway -- the ``_init_repo`` /
      ``_clone_repo`` probe must be spawn-free copies that add no registry
      key.
    """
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


def test_launch_worktree_creation_failure_yields_error_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If worktree creation fails, launch must return an error record, not raise."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"

    def failing_create_worktree(*args, **kwargs):
        raise RuntimeError("git worktree add failed: branch already exists")

    monkeypatch.setattr(launch_checkout, "create_worktree", failing_create_worktree)

    record = launch_devin_session(
        8,
        "agent/issue-8-conflict",
        tmp_path / "prompt.md",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
    )

    assert record.pid is None
    assert record.error is not None
    assert "worktree creation failed" in record.error
    assert record.worktree_path == ""

    payload = json.loads((sessions_dir / "issue-8.json").read_text(encoding="utf-8"))
    assert payload["pid"] is None
    assert payload["error"] is not None


def test_launch_worktree_foreign_writer_error_serializes_path_and_writes_clean_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for issue #1184.

    ``WorktreeForeignWriterError.worktree_path`` is a ``pathlib.Path``. If the
    launch shim inserts it into the failure ``SessionRecord`` without
    ``str()`` coercion, ``json.dump`` raises ``TypeError`` mid-write inside
    ``_write_json``, stranding a ``.tmp`` file and never producing a readable
    sidecar or a returned record — the caller instead sees an uncaught
    exception, which the orchestrator logs as a generic launch failure and
    burns a rework-cap slot on.
    """
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    foreign_path = tmp_path / "foreign-wt"

    def foreign_writer_create_worktree(*args, **kwargs):
        raise WorktreeForeignWriterError(
            worktree_path=foreign_path,
            pid=1234,
            session_id="abc",
        )

    monkeypatch.setattr(launch_checkout, "create_worktree", foreign_writer_create_worktree)

    # Must not raise: the whole point of the shim is to convert this
    # exception into a durable error record.
    record = launch_devin_session(
        9,
        "agent/issue-9-foreign",
        tmp_path / "prompt.md",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
    )

    assert record.failure_kind == "worktree_foreign_writer"
    assert isinstance(record.worktree_path, str)
    assert record.worktree_path == str(foreign_path)

    sidecar_path = sessions_dir / "issue-9.json"
    tmp_sidecar_path = sidecar_path.with_suffix(sidecar_path.suffix + ".tmp")

    assert sidecar_path.exists()
    assert not tmp_sidecar_path.exists()

    # json.loads must succeed cleanly — this is the assertion that would
    # fail (TypeError during json.dump, no file or a stranded .tmp instead)
    # if the str() coercion were reverted.
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["failure_kind"] == "worktree_foreign_writer"
    assert payload["worktree_path"] == str(foreign_path)


def test_launch_devin_session_fetch_failure_yields_error_record_not_exception(
    tmp_path: Path,
) -> None:
    """End-to-end test: real fetch failure inside create_worktree must return error record.

    This test forces a real git fetch failure by creating a repo with a broken origin URL,
    then calling launch_devin_session with base_ref that triggers a fetch. The adapter must
    catch the RuntimeError from create_worktree and return an error record, not raise.

    This is a mutation gate: if RuntimeError is removed from the except tuple in
    launch_devin_session, this test will fail with an uncaught exception.

    Setup cost (issue #3014): the one-commit remote and its clone come from the
    shared per-process git templates (``_init_repo`` / ``_clone_repo``) -- no git
    process once warm -- instead of eight hand-run ``git`` spawns (only the
    ``remote set-url`` that breaks ``origin`` still spawns). Process count is
    what the test ledger's call-phase time tracks on the Windows runners (same
    lever as #2569 and #3008). The real ``create_worktree`` fetch below is the
    behavior under test and stays real.
    """
    # A one-commit ``main`` remote, and a clone of it with ``origin`` configured
    # (the clone carries ``origin/HEAD``, which is what resolves ``base_ref=""``
    # to ``origin/main`` and so triggers the fetch).
    remote_repo = tmp_path / "remote"
    repo_root = tmp_path / "repo"
    _init_repo(remote_repo)
    _clone_repo(remote_repo, repo_root)

    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("do the thing", encoding="utf-8")

    # Break the origin remote to simulate a fetch failure
    _git(repo_root, "remote", "set-url", "origin", "file:///nonexistent/path")

    # Call launch_devin_session with base_ref that triggers a fetch
    # Empty string resolves to origin/main, which will trigger the fetch in create_worktree
    record = launch_devin_session(
        142,
        "agent/issue-142-fetch-failure",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        base_ref="",  # Triggers fetch of origin/main
    )

    # The adapter must catch the RuntimeError and return an error record
    assert record.pid is None
    assert record.error is not None
    assert "worktree creation failed" in record.error
    # The failure is the real base-ref fetch, not some other RuntimeError out of
    # create_worktree: pins that the template-built repos still resolve
    # ``base_ref=""`` to ``origin/main`` and reach the fetch.
    assert "Failed to fetch base ref" in record.error
    assert record.worktree_path == ""

    # Verify the sidecar was written with the error
    sidecar_path = sessions_dir / "issue-142.json"
    assert sidecar_path.exists()
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["pid"] is None
    assert payload["error"] is not None
    assert "worktree creation failed" in payload["error"]


def test_launch_render_error_returns_error_record_and_tears_down_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defense-in-depth: render errors past the load gate return error records, not exceptions."""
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

    # Template with an unknown placeholder that bypasses load validation
    record = launch_devin_session(
        1,
        "agent/issue-1",
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=("echo", "{unknown_placeholder}"),
    )

    # Must return an error record, not raise
    assert record.error is not None
    assert "command template rendering failed" in record.error
    assert record.pid is None

    # Worktree must have been torn down
    assert len(worktree_removed) == 1

    # Sidecar must record the error
    sidecar_path = sessions_dir / "issue-1.json"
    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["error"] is not None
    assert payload["pid"] is None


def test_launch_failure_then_retry_succeeds(tmp_path: Path) -> None:
    """Launch failure should clean up branch and worktree, allowing retry to succeed."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt text\n", encoding="utf-8")

    # Initialize a real git repo for the worktree to use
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

    # First launch fails (binary doesn't exist)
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

    # Verify the branch is deleted after the failure
    result = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name not in result.stdout

    # Second launch should succeed (using fake devin script)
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
    """Rework-mode launch failure should preserve the existing branch."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt text\n", encoding="utf-8")

    # Initialize a real git repo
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

    # Create the branch first (simulating a previous PR cycle)
    subprocess.run(
        ["git", "branch", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )

    # Verify the branch exists
    result = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name in result.stdout

    # Rework-mode launch fails (binary doesn't exist)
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

    # Verify the branch is preserved (not deleted)
    result = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name in result.stdout

    # Clean up
    subprocess.run(
        ["git", "branch", "-D", branch_name],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
