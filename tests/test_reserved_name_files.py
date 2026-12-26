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
    absolute = path if path.is_absolute() else Path.cwd() / path
    return "\\\\?\\" + os.path.normpath(str(absolute))


def _create_stray(path: Path, content: str = "stray\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        with open(_ext(path), "w", encoding="utf-8") as f:
            f.write(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _remove_stray(path: Path) -> None:
    if os.name == "nt":
        os.unlink(_ext(path))
    else:
        path.unlink(missing_ok=True)


def _on_disk(path: Path) -> bool:
    return path.name in os.listdir(path.parent)


@pytest.mark.parametrize(
    "rel_path",
    [
        "nul",
        "NUL",
        "Nul",
        "nul.txt",
        "NUL.JSON",
        "nul.",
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
        "sub\\nul",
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
        "com0",
        "com10",
        "lpt10",
        ".nul",
        "confix",
        "sub/null/x.py",
        "nul/nested_file.py",
    ],
)
def test_reserved_name_predicate_rejects_ordinary_names(rel_path: str) -> None:
    assert _is_windows_reserved_name_path(rel_path) is False


def test_reserved_name_is_not_worker_product_on_windows_only() -> None:
    matcher = _non_worker_product_matcher((), (), include_launcher_dirs=True)
    assert matcher("nul") is (os.name == "nt")
    assert matcher("sub/CON.py") is (os.name == "nt")
    assert matcher("null_device.py") is False
    assert matcher("src/nul_file.py") is False


def test_untracked_reserved_name_paths_enumerates_strays(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _create_stray(repo / "nul")
    _create_stray(repo / "sub" / "con")
    (repo / "null.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "worker.py").write_text("y = 2\n", encoding="utf-8")

    assert sorted(untracked_reserved_name_paths(repo)) == ["nul", "sub/con"]


def test_untracked_reserved_name_paths_degrades_on_probe_failure(tmp_path: Path) -> None:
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
        assert sweep == ReservedNameSweep()
        assert _on_disk(repo / "nul")


def test_sweep_never_deletes_tracked_reserved_name_content(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    if os.name == "nt":
        pytest.skip("git cannot index a reserved name on Windows")
    _create_stray(repo / "nul")
    _git(repo, "add", "nul")
    _git(repo, "commit", "-m", "add a POSIX-tracked file literally named nul")

    sweep = _sweep_reserved_name_strays(repo)

    assert sweep == ReservedNameSweep()
    assert _on_disk(repo / "nul")


def test_extended_length_form_spelling(tmp_path: Path) -> None:
    target = tmp_path / "nul"
    form = extended_length_form(target)
    assert form == "\\\\?\\" + os.path.normpath(str(target))
    if os.name == "nt":
        assert not form.startswith("\\\\?\\\\.")


@_REQUIRES_WINDOWS
def test_nul_only_worktree_is_not_worker_authored_dirt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _create_stray(repo / "nul")

    assert _worker_authored_dirty(repo) is False
    assert _worktree_dirty_reason(repo) is None


@pytest.mark.skipif(
    os.name == "nt", reason="asserts the POSIX default Windows deliberately changes"
)
def test_same_name_still_counts_as_source_work_off_windows(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "nul").write_text("ordinary file on POSIX\n", encoding="utf-8")

    reason = _worktree_dirty_reason(repo)
    assert reason is not None
    assert "nul" in reason
    assert _worktree_unsafe_kind_from_reason(reason) == WORKTREE_UNSAFE_KIND_UNCOMMITTED_WORK


def test_build_exclusions_appends_reserved_name_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    exclusions = _build_rescue_capture_exclusions(
        repo, (), (), reserved_name_paths=("nul", "sub/con")
    )

    assert ":(exclude)nul" in exclusions
    assert ":(exclude)sub/con" in exclusions


@_REQUIRES_WINDOWS
def test_capture_excludes_stray_and_keeps_worker_source(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    wt = repo / "wt-nul"
    _git(repo, "worktree", "add", str(wt), "-b", "agent/issue-3226-capture")

    _create_stray(wt / "nul")
    (wt / "README.md").write_text("worker edit\n", encoding="utf-8")

    capture = _capture_worktree_work_to_rescue_ref(repo, wt, 3226)

    assert capture.error is None
    assert capture.ref_name is not None
    assert capture.excluded_reserved_paths == ("nul",)
    assert _git(repo, "show", f"{capture.ref_name}:README.md").stdout == "worker edit\n"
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


@_REQUIRES_WINDOWS
def test_recovery_relaunch_sweeps_stray_and_emits_event(tmp_path: Path, fake_host) -> None:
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
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
    }
    fake_host(probe=FakeProcessProbe())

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

    events = query_events(state_file, kind="worktree_reserved_name_strays_removed")
    stray_events = [e for e in events if "nul" in e.get("payload", {}).get("removed_paths", [])]
    assert stray_events, "expected a worktree_reserved_name_strays_removed event for 'nul'"
    payload = stray_events[-1]["payload"]
    assert payload["issue_number"] == 3226
    assert payload["failed_paths"] == []

    remove_worktree(repo, info2.path, branch=branch_name)


@_REQUIRES_WINDOWS
def test_redispatch_captures_worker_source_past_stray(tmp_path: Path) -> None:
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

    assert _git(repo, "show", f"{rescue_ref}:README.md").stdout == "worker edit\n"
    show_nul = subprocess.run(
        ["git", "show", f"{rescue_ref}:nul"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert show_nul.returncode != 0

    events = query_events(state_file, kind="worktree_reserved_name_strays_removed")
    stray_events = [e for e in events if "nul" in e.get("payload", {}).get("removed_paths", [])]
    assert stray_events, "expected a worktree_reserved_name_strays_removed event for 'nul'"
    assert stray_events[-1]["payload"]["issue_number"] == 3226

    remove_worktree(repo, info2.path, branch=branch_name)


def test_capture_or_raise_retries_once_after_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    remove_worktree(repo, info2.path, branch=branch_name)


@_REQUIRES_WINDOWS
def test_remove_worktree_force_removes_worktree_holding_stray(tmp_path: Path) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)
    wt = repo / "wt-stray"
    _git(repo, "worktree", "add", str(wt), "-b", "agent/issue-3226-teardown")
    _create_stray(wt / "nul")

    assert remove_worktree(repo, wt, force=True, branch="agent/issue-3226-teardown") is True
    assert not wt.exists()
