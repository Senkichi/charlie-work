from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _clone_repo, _git, _init_repo
from _worktree_shared_fixtures import _force_capture_failure, _init_repo_with_remote
from charlie_work.config import OrchestratorConfig
from charlie_work.host.fakes import FakeProcessProbe
from charlie_work import worktree as worktree_module
from charlie_work.worktree import (
    RESCUE_REF_PREFIX,
    RescueCapture,
    WORKTREE_UNSAFE_KINDS,
    WORKTREE_UNSAFE_KIND_LOCAL_COMMITS,
    WORKTREE_UNSAFE_KIND_SHIM_DIRT,
    WorktreeInfo,
    WorktreeUnsafeError,
    LiveWorkerRedispatchError,
    _worktree_unsafe_kind_from_reason,
    create_worktree,
    read_worktree_marker,
    remove_worktree,
    write_worktree_marker,
)


def _seed_live_writer_worktree(
    repo_root: Path,
    branch_name: str,
    *,
    marker_pid: int,
    session_id: str,
    sessions_dir: Path,
) -> WorktreeInfo:
    info = create_worktree(repo_root, branch_name, base_ref="origin/main")
    (info.path / "worker_wip.txt").write_text("work in progress\n", encoding="utf-8")
    write_worktree_marker(info.path, marker_pid, session_id)
    sidecar = sessions_dir / "issue-1141.json"
    sidecar.write_text(
        json.dumps({"session_id": session_id, "pid": marker_pid, "process_start_time": 1.0}),
        encoding="utf-8",
    )
    return info


def test_worktree_unsafe_defers_when_writer_marker_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)

    branch_name = "agent/issue-1141-live-writer"
    sessions_dir = repo / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    marker_pid = 424242

    info = _seed_live_writer_worktree(
        repo,
        branch_name,
        marker_pid=marker_pid,
        session_id="session-1141-live",
        sessions_dir=sessions_dir,
    )

    recovery = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
    }

    fake_host(probe=FakeProcessProbe({marker_pid: None}))

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo,
            branch_name,
            base_ref="origin/main",
            recovery=recovery,
            sessions_dir=sessions_dir,
            config=OrchestratorConfig(),
            issue_number=1141,
        )

    assert exc_info.value.pid == marker_pid
    assert exc_info.value.probe_result == "live_writer_at_unsafe_evaluation"
    assert info.path.exists()
    assert (info.path / "worker_wip.txt").read_text(encoding="utf-8") == "work in progress\n"
    assert read_worktree_marker(info.path) is not None

    remove_worktree(repo, info.path, branch=branch_name)


def test_worktree_unsafe_still_escalates_when_writer_marker_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)

    branch_name = "agent/issue-1141-dead-writer"
    sessions_dir = repo / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    marker_pid = 424242

    info = _seed_live_writer_worktree(
        repo,
        branch_name,
        marker_pid=marker_pid,
        session_id="session-1141-dead",
        sessions_dir=sessions_dir,
    )

    recovery = {
        "branch_name": branch_name,
        "status": "dispatched",
        "worker_pid": 999999,
        "worker_process_start_time": 0.0,
    }

    fake_host(probe=FakeProcessProbe())
    _force_capture_failure(monkeypatch)

    with pytest.raises(WorktreeUnsafeError, match="worktree has uncommitted source work"):
        create_worktree(
            repo,
            branch_name,
            base_ref="origin/main",
            recovery=recovery,
            sessions_dir=sessions_dir,
            config=OrchestratorConfig(),
            issue_number=1141,
        )

    assert info.path.exists()
    assert (info.path / "worker_wip.txt").read_text(encoding="utf-8") == "work in progress\n"

    remove_worktree(repo, info.path, branch=branch_name)


def test_worktree_unsafe_error_classifies_shim_dirt_from_uncommitted_modifications() -> None:
    exc = WorktreeUnsafeError("worktree has uncommitted modifications")
    assert exc.kind == "worktree_unsafe_shim_dirt"


def test_worktree_unsafe_error_classifies_local_commits_from_unpushed_commits() -> None:
    exc = WorktreeUnsafeError("worktree has 1 local commit(s) not on remote branch")
    assert exc.kind == "worktree_unsafe_local_commits"


def test_worktree_unsafe_error_explicit_kind_overrides_reason_derivation() -> None:
    exc = WorktreeUnsafeError(
        "worktree has uncommitted modifications",
        kind="worktree_unsafe_local_commits",
    )
    assert exc.kind == "worktree_unsafe_local_commits"


def test_worktree_unsafe_error_rejects_unrecognized_explicit_kind() -> None:
    with pytest.raises(ValueError):
        WorktreeUnsafeError(
            "worktree has uncommitted modifications",
            kind="worktree_unsafe_bogus",
        )


def test_worktree_unsafe_error_derived_kind_is_always_a_known_kind() -> None:
    exc = WorktreeUnsafeError("worktree is in an unexpected state")
    assert exc.kind in WORKTREE_UNSAFE_KINDS


def test_worktree_unsafe_kind_fallback_is_local_commits_not_shim_dirt() -> None:
    assert (
        _worktree_unsafe_kind_from_reason("worktree is in an unexpected state")
        == WORKTREE_UNSAFE_KIND_LOCAL_COMMITS
    )
    exc = WorktreeUnsafeError("worktree is in an unexpected state")
    assert exc.kind == WORKTREE_UNSAFE_KIND_LOCAL_COMMITS


def test_worktree_unsafe_kind_shim_dirt_reason_classifies_as_shim_dirt() -> None:
    assert (
        _worktree_unsafe_kind_from_reason("worktree has uncommitted modifications")
        == WORKTREE_UNSAFE_KIND_SHIM_DIRT
    )
    exc = WorktreeUnsafeError("worktree has uncommitted modifications")
    assert exc.kind == WORKTREE_UNSAFE_KIND_SHIM_DIRT


def test_rescue_capture_preserves_dirty_worktree_and_permits_reset(
    tmp_path: Path,
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)

    branch_name = "agent/issue-849-rescue-ac1"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")

    (info1.path / "README.md").write_text("modified by worker\n", encoding="utf-8")
    (info1.path / "worker_new_file.txt").write_text(
        "new untracked worker content\n", encoding="utf-8"
    )

    pre_reset_readme = (info1.path / "README.md").read_text(encoding="utf-8")
    pre_reset_new_file = (info1.path / "worker_new_file.txt").read_text(encoding="utf-8")

    info2 = create_worktree(repo, branch_name, base_ref="origin/main", issue_number=849)

    assert info2.rescue_capture is not None
    assert info2.rescue_capture.ref_name is not None
    assert info2.rescue_capture.error is None
    assert info2.rescue_capture.ref_name.startswith(RESCUE_REF_PREFIX)

    rescue_ref = info2.rescue_capture.ref_name

    rescued_readme = _git(repo, "show", f"{rescue_ref}:README.md").stdout
    assert rescued_readme == pre_reset_readme

    rescued_new_file = _git(repo, "show", f"{rescue_ref}:worker_new_file.txt").stdout
    assert rescued_new_file == pre_reset_new_file

    remove_worktree(repo, info2.path, branch=branch_name)


def test_rescue_capture_failure_still_raises_worktree_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)

    branch_name = "agent/issue-849-rescue-ac2"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")

    (info1.path / "worker_wip.txt").write_text("work in progress\n", encoding="utf-8")

    monkeypatch.setattr(
        "charlie_work.worktree._capture_worktree_work_to_rescue_ref",
        lambda *args, **kwargs: RescueCapture(
            ref_name=None, commit_sha=None, error="forced capture failure"
        ),
    )

    with pytest.raises(WorktreeUnsafeError, match="worktree has uncommitted source work"):
        create_worktree(repo, branch_name, base_ref="origin/main", issue_number=849)

    assert info1.path.exists()
    assert (info1.path / "worker_wip.txt").read_text(encoding="utf-8") == "work in progress\n"

    remove_worktree(repo, info1.path, branch=branch_name)


def test_rescue_capture_excludes_scaffolding(
    tmp_path: Path,
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)

    from charlie_work.config import DispatchConfig, OrchestratorConfig

    config = OrchestratorConfig(dispatch=DispatchConfig(injected_paths=(".charlie-writer.json",)))

    branch_name = "agent/issue-849-rescue-ac3"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main", config=config)

    (info1.path / "worker_authored.txt").write_text("worker content\n", encoding="utf-8")
    (info1.path / ".charlie-writer.json").write_text('{"injected": true}\n', encoding="utf-8")

    info2 = create_worktree(
        repo, branch_name, base_ref="origin/main", issue_number=849, config=config
    )

    assert info2.rescue_capture is not None
    assert info2.rescue_capture.ref_name is not None
    rescue_ref = info2.rescue_capture.ref_name

    rescued_worker = _git(repo, "show", f"{rescue_ref}:worker_authored.txt").stdout
    assert rescued_worker == "worker content\n"

    show_result = subprocess.run(
        ["git", "show", f"{rescue_ref}:.charlie-writer.json"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert show_result.returncode != 0

    remove_worktree(repo, info2.path, branch=branch_name)


def test_rescue_capture_excludes_launcher_owned_shim_dirt(
    tmp_path: Path,
) -> None:
    remote, repo = _init_repo_with_remote(tmp_path)

    branch_name = "agent/issue-1391-rescue-shim-dirt"
    info = create_worktree(repo, branch_name, base_ref="origin/main")

    worker_readme = "modified by worker\n"
    (info.path / "README.md").write_text(worker_readme, encoding="utf-8")
    worker_new = "real worker edit\n"
    (info.path / "worker_real_edit.txt").write_text(worker_new, encoding="utf-8")

    (info.path / ".devin").mkdir(exist_ok=True)
    (info.path / ".devin" / "config.json").write_text('{"shim": true}\n', encoding="utf-8")
    (info.path / ".git_worktree_dir").mkdir(exist_ok=True)
    (info.path / ".git_worktree_dir" / "marker").write_text("shim marker\n", encoding="utf-8")
    pr_body = "draft PR body\n"
    (info.path / "PR_BODY_1391.md").write_text(pr_body, encoding="utf-8")

    capture = worktree_module._capture_worktree_work_to_rescue_ref(
        repo, info.path, issue_number=1391
    )

    assert capture.error is None, f"capture failed: {capture.error}"
    assert capture.ref_name is not None
    assert capture.ref_name.startswith(RESCUE_REF_PREFIX)
    rescue_ref = capture.ref_name

    assert _git(repo, "show", f"{rescue_ref}:README.md").stdout == worker_readme
    assert _git(repo, "show", f"{rescue_ref}:worker_real_edit.txt").stdout == worker_new

    for shim_path in (
        ".devin/config.json",
        ".git_worktree_dir/marker",
        "PR_BODY_1391.md",
    ):
        show_result = subprocess.run(
            ["git", "show", f"{rescue_ref}:{shim_path}"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert show_result.returncode != 0, (
            f"shim path {shim_path!r} leaked into the rescue tree; "
            f"git show returned {show_result.returncode} with stdout="
            f"{show_result.stdout!r}"
        )

    tree_paths = _git(repo, "ls-tree", "-r", "--name-only", rescue_ref).stdout.splitlines()
    leaked = [
        p
        for p in tree_paths
        if p.startswith(".devin/")
        or p.startswith(".git_worktree_dir/")
        or p.startswith("PR_BODY")
        or p in (".worker-pr-body.md", "_pr_body.md")
    ]
    assert leaked == [], f"launcher-owned shim paths leaked into rescue tree: {leaked}"

    remove_worktree(repo, info.path, branch=branch_name)


def test_rescue_capture_emits_event_retrievable_via_query_events(
    tmp_path: Path,
) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.instrumentation import query_events
    from charlie_work.paths import runtime_paths

    remote, repo = _init_repo_with_remote(tmp_path)

    config = OrchestratorConfig()
    paths = runtime_paths(repo, config.runtime.state_dir)
    state_file = paths.state_file

    branch_name = "agent/issue-849-rescue-ac4"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")

    (info1.path / "worker_wip.txt").write_text("rescue me\n", encoding="utf-8")

    info2 = create_worktree(
        repo, branch_name, base_ref="origin/main", issue_number=849, config=config
    )

    assert info2.rescue_capture is not None
    assert info2.rescue_capture.ref_name is not None
    rescue_ref = info2.rescue_capture.ref_name

    events = query_events(state_file, kind="worktree_rescue_captured")
    assert len(events) >= 1
    rescue_events = [e for e in events if e.get("payload", {}).get("rescue_ref") == rescue_ref]
    assert len(rescue_events) == 1
    payload = rescue_events[0]["payload"]
    assert payload["rescue_ref"] == rescue_ref
    assert payload["issue_number"] == 849
    assert payload["commit_sha"] is not None

    remove_worktree(repo, info2.path, branch=branch_name)


def test_rework_reuse_capture_cleans_worktree_before_ff(
    tmp_path: Path,
) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    repo = tmp_path / "repo"
    _clone_repo(remote_repo, repo)

    branch_name = "agent/issue-849-rework-reuse-clean"
    info1 = create_worktree(repo, branch_name, base_ref="origin/main")
    _git(repo, "push", "origin", branch_name)

    dirty_readme = "modified by worker\n"
    (info1.path / "README.md").write_text(dirty_readme, encoding="utf-8")
    (info1.path / "worker_untracked.txt").write_text(
        "untracked worker content\n", encoding="utf-8"
    )

    _git(remote_repo, "checkout", branch_name)
    (remote_repo / "file2.txt").write_text("remote change\n", encoding="utf-8")
    _git(remote_repo, "add", "file2.txt")
    _git(remote_repo, "commit", "-m", "add file2 on remote")
    remote_tip = _git(remote_repo, "rev-parse", "HEAD").stdout.strip()
    _git(remote_repo, "checkout", "main")

    info2 = create_worktree(repo, branch_name, rework=True, issue_number=849)

    assert info2.rescue_capture is not None
    assert info2.rescue_capture.ref_name is not None
    assert info2.rescue_capture.error is None
    rescue_ref = info2.rescue_capture.ref_name

    assert info2.path == info1.path
    assert _git(info2.path, "rev-parse", "HEAD").stdout.strip() == remote_tip

    assert (info2.path / "README.md").read_text(encoding="utf-8") == "hello\n"

    assert not (info2.path / "worker_untracked.txt").exists()

    assert (info2.path / "file2.txt").read_text(encoding="utf-8") == "remote change\n"

    status = _git(info2.path, "status", "--porcelain")
    assert status.stdout.strip() == ""

    rescued_readme = _git(repo, "show", f"{rescue_ref}:README.md").stdout
    assert rescued_readme == dirty_readme
    rescued_untracked = _git(repo, "show", f"{rescue_ref}:worker_untracked.txt").stdout
    assert rescued_untracked == "untracked worker content\n"

    remove_worktree(repo, info2.path, branch=branch_name)
