"""Issue #3226: Windows-reserved device-name stray files in a worktree.

An MSYS/Git-Bash ``... > nul`` redirect materializes a real file literally
named ``nul``. Git can list it but can never index, clean, or tree-remove
it, so one stray makes every later launch on that worktree fail the same
way — it reads as uncommitted source work the rescue capture can never
stage, the capture/refusal repeats on every requeue, and the issue
escalates permanently.

These tests pin the layered fix: the stray reclassifies as
non-worker-product *on Windows only* (POSIX keeps the #2019 loss-averse
default for the same name), the rescue capture excludes it from
``git add``, and strays are deleted through the extended-length ``\\?\\``
form before dirt is judged and before teardown.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _git, _init_repo
from _worktree_shared_fixtures import _init_repo_with_remote
from charlie_work import worktree as worktree_module
from charlie_work.config import OrchestratorConfig
from charlie_work.non_worker_product import (
    _is_windows_reserved_name_path,
    _non_worker_product_matcher,
)
from charlie_work.rescue_capture_exclusions import _build_rescue_capture_exclusions
from charlie_work.reserved_name_files import (
    ReservedNameSweep,
    _sweep_reserved_name_strays,
    extended_length_form,
    remove_reserved_name_strays,
    untracked_reserved_name_paths,
)
from charlie_work.worktree import (
    WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK,
    RescueCapture,
    _capture_worktree_work_to_rescue_ref,
    _worker_authored_dirty,
    _worktree_dirty_reason,
    _worktree_unsafe_kind_from_reason,
    create_worktree,
    remove_worktree,
)

_REQUIRES_WINDOWS = pytest.mark.skipif(
    os.name != "nt",
    reason="a real reserved-name file is creatable only via the \\\\?\\ form on Windows",
)


def _ext(path: Path) -> str:
    """Extended-length ``\\\\?\\`` spelling — the only form that reaches a
    real reserved-name file on Windows (every other spelling is normalized
    to the device itself — including ``os.path.abspath``, which maps a
    trailing reserved name to ``\\\\.\\<name>`` since Python 3.13)."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    return "\\\\?\\" + os.path.normpath(str(absolute))


def _create_stray(path: Path, content: str = "stray\n") -> Path:
    """Create a file whose final component is a Windows reserved device name.

    On Windows an ordinary ``open`` on ``nul`` would address the device
    itself (it "succeeds" writing nowhere), so creation goes through the
    extended-length form — the same form ``os.unlink`` needs to delete it.
    On POSIX the same name is an ordinary file and a plain write works;
    tests using this helper there exercise the platform-pure predicate and
    sweep core, not the device.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        with open(_ext(path), "w", encoding="utf-8") as f:
            f.write(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _remove_stray(path: Path) -> None:
    """Delete a stray created by ``_create_stray`` (same extended-length
    spelling on Windows; ``git clean``/plain ``unlink`` cannot do this)."""
    if os.name == "nt":
        os.unlink(_ext(path))
    else:
        path.unlink(missing_ok=True)


def _on_disk(path: Path) -> bool:
    """True iff the file exists *as a directory entry*.

    ``os.path.exists``/``Path.exists`` cannot be used for a reserved name:
    on Windows the stat resolves to the device, which always exists — the
    exact trap this issue works around. Listing the parent is the honest
    check.
    """
    return path.name in os.listdir(path.parent)


# --- the name predicate --------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "nul",
        "NUL",
        "Nul",
        "nul.txt",
        "NUL.JSON",
        "nul.",  # Windows strips the trailing dot -> still reserved
        "con",
        "CON",
        "con.log",
        "aux",
        "prn",
        "com1",
        "COM5",
        "com9",
        "lpt1",
        "lpt9",
        "lpt3.txt",
        "sub/nul",
        "a/deep/COM3.py",
        "dir.with.dots/aux",
        "sub\\nul",  # Windows-style separator, as a native probe would emit
    ],
)
def test_reserved_name_predicate_recognizes_windows_reserved_names(rel_path: str) -> None:
    assert _is_windows_reserved_name_path(rel_path) is True


@pytest.mark.parametrize(
    "rel_path",
    [
        "null",
        "nulls",
        "nul_file.py",
        "nul-file.py",
        "console.py",
        "auxiliary.txt",
        "prn2.txt",
        "com0",  # only com1-com9 are reserved
        "com10",
        "lpt10",
        ".nul",  # leading dot: the base is empty — legal even on Windows
        "confix",
        "sub/null/x.py",
        "nul/nested_file.py",  # a *directory* named nul is not the stray shape
    ],
)
def test_reserved_name_predicate_rejects_ordinary_names(rel_path: str) -> None:
    assert _is_windows_reserved_name_path(rel_path) is False


def test_reserved_name_is_not_worker_product_on_windows_only() -> None:
    """The platform gate is what keeps the fix honest: on Windows the stray
    cannot be indexed so it is classified non-worker-product; on POSIX the
    identical name is an ordinary, indexable file and keeps the #2019
    loss-averse default of counting as worker-authored dirt."""
    matcher = _non_worker_product_matcher((), (), include_launcher_dirs=True)
    assert matcher("nul") is (os.name == "nt")
    assert matcher("sub/CON.py") is (os.name == "nt")
    # Negative controls regardless of platform:
    assert matcher("null_device.py") is False
    assert matcher("src/nul_file.py") is False


# --- enumeration + sweep (the filesystem half) ----------------------------


def test_untracked_reserved_name_paths_enumerates_strays(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _create_stray(repo / "nul")
    _create_stray(repo / "sub" / "con")
    # Control: ordinary untracked files, including a near-miss name.
    (repo / "null.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "worker.py").write_text("y = 2\n", encoding="utf-8")

    assert sorted(untracked_reserved_name_paths(repo)) == ["nul", "sub/con"]


def test_untracked_reserved_name_paths_degrades_on_probe_failure(tmp_path: Path) -> None:
    # Not a git repo: ``git ls-files`` fails and the enumeration degrades to
    # "no strays" rather than crashing a launch path.
    assert untracked_reserved_name_paths(tmp_path) == []
    assert _sweep_reserved_name_strays(tmp_path) == ReservedNameSweep()


def test_sweep_removes_strays_and_leaves_ordinary_dirt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _create_stray(repo / "nul")
    _create_stray(repo / "sub" / "com3")
    (repo / "worker.py").write_text("y = 2\n", encoding="utf-8")

    sweep = _sweep_reserved_name_strays(repo)

    assert sorted(sweep.removed) == ["nul", "sub/com3"]
    assert sweep.failed == ()
    assert not _on_disk(repo / "nul")
    assert not _on_disk(repo / "sub" / "com3")
    # The sweep is not a clean — ordinary untracked work is untouched.
    assert (repo / "worker.py").exists()


def test_remove_reserved_name_strays_platform_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _create_stray(repo / "nul")

    sweep = remove_reserved_name_strays(repo)

    if os.name == "nt":
        assert sweep.removed == ("nul",)
        assert not _on_disk(repo / "nul")
    else:
        # POSIX: ``nul`` is an ordinary, indexable file — worker dirt under
        # the #2019 default — and the sweep must not touch it.
        assert sweep == ReservedNameSweep()
        assert _on_disk(repo / "nul")


def test_sweep_never_deletes_tracked_reserved_name_content(tmp_path: Path) -> None:
    """The enumeration comes from ``git ls-files --others``: a tracked file
    named ``nul`` (possible on a repo cloned from a POSIX author) is not
    untracked, so the sweep must leave it — sweeping tracked content would
    be a delete the fix never authorized."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    if os.name == "nt":
        # ``git add`` cannot index the name on Windows, so a tracked file
        # named ``nul`` cannot be constructed there even via ``\\?\``.
        pytest.skip("git cannot index a reserved name on Windows")
    _create_stray(repo / "nul")
    _git(repo, "add", "nul")
    _git(repo, "commit", "-m", "add a POSIX-tracked file literally named nul")

    sweep = _sweep_reserved_name_strays(repo)

    assert sweep == ReservedNameSweep()
    assert _on_disk(repo / "nul")


def test_extended_length_form_spelling(tmp_path: Path) -> None:
    """The extended-length spelling must carry the *literal* absolute path —
    pinned against ``os.path.normpath`` precisely because
    ``os.path.abspath`` maps a trailing reserved name onto ``\\\\.\\<name>``
    (the device) since Python 3.13."""
    target = tmp_path / "nul"
    form = extended_length_form(target)
    assert form == "\\\\?\\" + os.path.normpath(str(target))
    if os.name == "nt":
        # The regression this guards: never the device-namespace spelling.
        assert not form.startswith("\\\\?\\\\.")


# --- dirty classification -------------------------------------------------


@_REQUIRES_WINDOWS
def test_nul_only_worktree_is_not_worker_authored_dirt(tmp_path: Path) -> None:
    """The exact #3226 shape: a worktree whose only dirt is the redirect
    stray must not be judged to hold uncommitted source work."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    _create_stray(repo / "nul")

    assert _worker_authored_dirty(repo) is False
    assert _worktree_dirty_reason(repo) is None


@pytest.mark.skipif(
    os.name == "nt", reason="asserts the POSIX default Windows deliberately changes"
)
def test_same_name_still_counts_as_source_work_off_windows(tmp_path: Path) -> None:
    """On POSIX ``nul`` is an ordinary, indexable file: the #2019 default
    must keep it classified as worker-authored dirt, kind and all. This is
    the guard against the fix leaking off Windows."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "nul").write_text("ordinary file on POSIX\n", encoding="utf-8")

    reason = _worktree_dirty_reason(repo)
    assert reason is not None
    assert "nul" in reason
    assert _worktree_unsafe_kind_from_reason(reason) == WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK


# --- the rescue-capture layer ---------------------------------------------


def test_build_exclusions_appends_reserved_name_paths(tmp_path: Path) -> None:
    """``reserved_name_paths`` bypass the ignore-advice filter: a literal
    ``:(exclude)`` entry per stray even where ``os.path.exists`` stats the
    device instead of the file (Windows) or the file is absent."""
    repo = tmp_path / "repo"
    _init_repo(repo)

    exclusions = _build_rescue_capture_exclusions(
        repo, (), (), reserved_name_paths=("nul", "sub/con")
    )

    assert ":(exclude)nul" in exclusions
    assert ":(exclude)sub/con" in exclusions


@_REQUIRES_WINDOWS
def test_capture_excludes_stray_and_keeps_worker_source(tmp_path: Path) -> None:
    """On Windows the stray is excluded from ``git add`` — the command that
    #3226 showed failing — while real worker-authored edits around it are
    captured, and the stray is named on the result."""
    remote, repo = _init_repo_with_remote(tmp_path)
    wt = repo / "wt-nul"
    _git(repo, "worktree", "add", str(wt), "-b", "agent/issue-3226-capture")

    _create_stray(wt / "nul")
    (wt / "README.md").write_text("worker edit\n", encoding="utf-8")

    capture = _capture_worktree_work_to_rescue_ref(repo, wt, 3226)

    assert capture.error is None
    assert capture.ref_name is not None
    assert capture.excluded_reserved_paths == ("nul",)
    # Worker source made it into the rescue tree byte-for-byte.
    assert _git(repo, "show", f"{capture.ref_name}:README.md").stdout == "worker edit\n"
    # The stray is absent from the rescue tree.
    ls_tree = subprocess.run(
        ["git", "ls-tree", "--name-only", "-r", capture.ref_name],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "nul" not in ls_tree.stdout.split()

    remove_worktree(repo, wt, force=True, branch="agent/issue-3226-capture")


@pytest.mark.skipif(
    os.name == "nt", reason="asserts POSIX capture semantics for an ordinary file named nul"
)
def test_capture_preserves_same_name_as_real_work_off_windows(tmp_path: Path) -> None:
    """POSIX control for the exclusion gate: a file named ``nul`` there is
    indexable, indexable means capturable, and the capture must keep it —
    the #2019 loss-averse contract, unchanged off Windows."""
    remote, repo = _init_repo_with_remote(tmp_path)
    wt = repo / "wt-nul"
    _git(repo, "worktree", "add", str(wt), "-b", "agent/issue-3226-capture-posix")

    (wt / "nul").write_text("posix-real\n", encoding="utf-8")
    (wt / "README.md").write_text("worker edit\n", encoding="utf-8")

    capture = _capture_worktree_work_to_rescue_ref(repo, wt, 3226)

    assert capture.error is None
    assert capture.ref_name is not None
    assert capture.excluded_reserved_paths == ()
    assert _git(repo, "show", f"{capture.ref_name}:nul").stdout == "posix-real\n"
    assert _git(repo, "show", f"{capture.ref_name}:README.md").stdout == "worker edit\n"

    remove_worktree(repo, wt, force=True, branch="agent/issue-3226-capture-posix")


# --- the escalation path the issue reports --------------------------------


@_REQUIRES_WINDOWS
def test_recovery_relaunch_sweeps_stray_and_emits_event(tmp_path: Path, fake_host) -> None:
    """The reported scenario end-to-end: a worker's ``> nul`` redirect left
    a stray, the worker died before pushing, and the next recovery launch
    on that worktree must proceed instead of escalating worktree_unsafe.

    Before the fix the stray read as uncommitted source work whose rescue
    capture could never stage it — WorktreeUnsafeError on every requeue,
    the permanent ``human_needed`` escalation of the issue.
    """
    from charlie_work.host.fakes import FakeProcessProbe
    from charlie_work.instrumentation import query_events
    from charlie_work.paths import runtime_paths

    remote, repo = _init_repo_with_remote(tmp_path)
    config = OrchestratorConfig()
    state_file = runtime_paths(repo, config.runtime.state_dir).state_file

    branch_name = "agent/issue-3226-recovery"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")
    _create_stray(info1.path / "nul")

    sessions_dir = repo / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    recovery = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,  # dead — the probe must not defer
        "worker_process_start_time": 0.0,
    }
    fake_host(probe=FakeProcessProbe())

    # The killed-before-push recovery path must not raise: the stray is
    # swept, the worktree and branch are removed, and a fresh worktree is
    # created — the escalation the issue reported never fires.
    info2 = create_worktree(
        repo,
        branch_name,
        base_ref="origin/main",
        recovery=recovery,
        sessions_dir=sessions_dir,
        config=config,
        issue_number=3226,
    )
    assert info2.path.is_dir()
    assert not _on_disk(info2.path / "nul")

    # The sweep is observable: an event names the removed stray.
    events = query_events(state_file, kind="worktree_reserved_name_strays_removed")
    stray_events = [e for e in events if "nul" in e.get("payload", {}).get("removed_paths", [])]
    assert stray_events, "expected a worktree_reserved_name_strays_removed event for 'nul'"
    payload = stray_events[-1]["payload"]
    assert payload["issue_number"] == 3226
    assert payload["failed_paths"] == []

    # Clean up.
    remove_worktree(repo, info2.path, branch=branch_name)


@_REQUIRES_WINDOWS
def test_redispatch_captures_worker_source_past_stray(tmp_path: Path) -> None:
    """A stray alongside *real* worker edits: the capture must still run —
    the source lands on the rescue ref — and the stray must not stage,
    must not survive the clean, and must be named in the event."""
    from charlie_work.instrumentation import query_events
    from charlie_work.paths import runtime_paths

    remote, repo = _init_repo_with_remote(tmp_path)
    config = OrchestratorConfig()
    state_file = runtime_paths(repo, config.runtime.state_dir).state_file

    branch_name = "agent/issue-3226-rescue"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")

    _create_stray(info1.path / "nul")
    (info1.path / "README.md").write_text("worker edit\n", encoding="utf-8")

    info2 = create_worktree(
        repo,
        branch_name,
        base_ref="origin/main",
        issue_number=3226,
        config=config,
    )

    assert info2.rescue_capture is not None
    assert info2.rescue_capture.error is None
    assert info2.rescue_capture.ref_name is not None
    rescue_ref = info2.rescue_capture.ref_name

    # Real work is preserved byte-for-byte; the stray is not in the tree.
    assert _git(repo, "show", f"{rescue_ref}:README.md").stdout == "worker edit\n"
    show_nul = subprocess.run(
        ["git", "show", f"{rescue_ref}:nul"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert show_nul.returncode != 0

    # In the full launch flow the stray is swept *before* dirt is judged,
    # so by capture time it no longer exists — the sweep's own event, not
    # the exclusion pathspec, is what records it here.
    events = query_events(state_file, kind="worktree_reserved_name_strays_removed")
    stray_events = [e for e in events if "nul" in e.get("payload", {}).get("removed_paths", [])]
    assert stray_events, "expected a worktree_reserved_name_strays_removed event for 'nul'"
    assert stray_events[-1]["payload"]["issue_number"] == 3226

    # Clean up.
    remove_worktree(repo, info2.path, branch=branch_name)


def test_capture_or_raise_retries_once_after_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bounded retry in ``_capture_or_raise``: a first-capture failure
    (the shape a stray appearing mid-flight produces) is retried once after
    a sweep, and the retry's success rescues the work instead of refusing."""
    remote, repo = _init_repo_with_remote(tmp_path)

    branch_name = "agent/issue-3226-retry"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")
    (info1.path / "worker_wip.txt").write_text("work in progress\n", encoding="utf-8")

    original = worktree_module._capture_worktree_work_to_rescue_ref
    calls = 0

    def flaky_capture(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return RescueCapture(
                ref_name=None,
                commit_sha=None,
                error="capture failed at add/write-tree stage: simulated",
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(worktree_module, "_capture_worktree_work_to_rescue_ref", flaky_capture)

    info2 = create_worktree(repo, branch_name, base_ref="origin/main", issue_number=3226)

    assert calls == 2
    assert info2.rescue_capture is not None
    assert info2.rescue_capture.error is None
    assert info2.rescue_capture.ref_name is not None
    assert (
        _git(repo, "show", f"{info2.rescue_capture.ref_name}:worker_wip.txt").stdout
        == "work in progress\n"
    )

    # Clean up.
    remove_worktree(repo, info2.path, branch=branch_name)


# --- teardown -------------------------------------------------------------


@_REQUIRES_WINDOWS
def test_remove_worktree_force_removes_worktree_holding_stray(tmp_path: Path) -> None:
    """``git worktree remove`` and ``shutil.rmtree`` both fail on the stray
    ("Directory not empty" / WinError 5). Under force the sweep deletes it
    via the extended-length form first, so a leftover cannot make the
    worktree unremovable."""
    remote, repo = _init_repo_with_remote(tmp_path)
    wt = repo / "wt-stray"
    _git(repo, "worktree", "add", str(wt), "-b", "agent/issue-3226-teardown")
    _create_stray(wt / "nul")

    assert remove_worktree(repo, wt, force=True, branch="agent/issue-3226-teardown") is True
    assert not wt.exists()
