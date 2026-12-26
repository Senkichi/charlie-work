from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from _sessions_db_fixtures import make_sessions_db
from _worktree_fixtures import (
    _clone_repo,
    _clone_with_pushed_branch,
    _git,
    _init_repo,
    _push_sibling_commit,
)

from charlie_work import worktree as worktree_mod
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    PostMortemConfig,
    WorkerRoleConfig,
)
from charlie_work.subprocess_runner import RunResult, run_captured
from charlie_work.worktree import (
    OPERATOR_MARKER_KIND,
    OPERATOR_MARKER_SESSION_ID,
    LiveWorkerRedispatchError,
    WorktreeForeignWriterError,
    create_worktree,
    read_worktree_marker,
    write_worktree_marker,
)


def test_rework_recovery_refuses_foreign_worktree_without_marker(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-recovery"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)
    (foreign_wt / "partial.txt").write_text("foreign edits\n", encoding="utf-8")

    recovery = {"branch_name": branch}
    with pytest.raises(WorktreeForeignWriterError) as exc_info:
        create_worktree(
            repo_root,
            branch,
            rework=True,
            recovery=recovery,
            worktrees_dir=tmp_path / "managed",
        )

    assert exc_info.value.worktree_path == foreign_wt
    assert (foreign_wt / "partial.txt").read_text(encoding="utf-8") == "foreign edits\n"


@pytest.mark.parametrize(
    "marker_kwargs",
    [
        pytest.param(
            {
                "pid": 0,
                "session_id": OPERATOR_MARKER_SESSION_ID,
                "kind": OPERATOR_MARKER_KIND,
            },
            id="operator-kind-marker",
        ),
        pytest.param(
            {"pid": 4242, "session_id": "operator-9f8e7d"},
            id="operator-session-id",
        ),
        pytest.param(
            {"pid": 0, "session_id": "worker-session"},
            id="nonpositive-pid",
        ),
    ],
)
def test_rework_recovery_refuses_non_worker_marker(tmp_path: Path, marker_kwargs: dict) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-marker-kind"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)
    (foreign_wt / "partial.txt").write_text("foreign edits\n", encoding="utf-8")
    write_worktree_marker(foreign_wt, **marker_kwargs)

    with pytest.raises(WorktreeForeignWriterError) as exc_info:
        create_worktree(
            repo_root,
            branch,
            rework=True,
            recovery={"branch_name": branch},
            worktrees_dir=tmp_path / "managed",
        )

    assert exc_info.value.worktree_path == foreign_wt
    assert "ownership" in str(exc_info.value)
    assert (foreign_wt / "partial.txt").read_text(encoding="utf-8") == "foreign edits\n"


def test_rework_recovery_adopts_marked_foreign_worktree(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-recovery-marked"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)
    (foreign_wt / "partial.txt").write_text("dead worker's partial work\n", encoding="utf-8")

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    write_worktree_marker(foreign_wt, 99999999, "dead-session")

    recovery = {"branch_name": branch}
    info = create_worktree(
        repo_root,
        branch,
        rework=True,
        recovery=recovery,
        worktrees_dir=tmp_path / "managed",
        sessions_dir=sessions_dir,
    )

    assert info.path == foreign_wt
    assert info.foreign_adopted is True
    assert (foreign_wt / "partial.txt").read_text(encoding="utf-8") == (
        "dead worker's partial work\n"
    )


def test_recovery_dispatch_routes_to_foreign_adoption(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-recovery-route"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)
    (foreign_wt / "partial.txt").write_text("dead worker's partial work\n", encoding="utf-8")

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    write_worktree_marker(foreign_wt, 99999999, "dead-session")

    info = create_worktree(
        repo_root,
        branch,
        rework=False,
        recovery={"branch_name": branch},
        worktrees_dir=tmp_path / "managed",
        sessions_dir=sessions_dir,
    )

    assert info.path == foreign_wt
    assert info.foreign_adopted is True
    assert (foreign_wt / "partial.txt").read_text(encoding="utf-8") == (
        "dead worker's partial work\n"
    )

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_recovery_dispatch_refuses_unmarked_foreign(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-recovery-refuse"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)

    with pytest.raises(WorktreeForeignWriterError) as exc_info:
        create_worktree(
            repo_root,
            branch,
            rework=False,
            recovery={"branch_name": branch},
            worktrees_dir=tmp_path / "managed",
        )

    assert exc_info.value.worktree_path == foreign_wt
    assert "ownership" in str(exc_info.value)

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_recovery_liveness_probe_targets_foreign_checkout_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    branch = "agent/issue-1476-probe-path"
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), "-b", branch)
    (foreign_wt / "partial.txt").write_text("worker output\n", encoding="utf-8")

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    write_worktree_marker(foreign_wt, 99999999, "dead-session")

    db_path = tmp_path / "sessions.db"
    now = datetime.now(UTC).isoformat()
    make_sessions_db(
        db_path,
        session_id="session-1",
        working_directory=str(foreign_wt),
        created_at=now,
        rows=[{"role": "tool", "content": "tool result", "created_at": now}],
    )

    probed_paths: list[str] = []
    real_probe = worktree_mod.real_activity_for_worker

    def recording_probe(pm_config, worktree_path, *args, **kwargs):  # type: ignore[no-untyped-def]
        probed_paths.append(worktree_path)
        return real_probe(pm_config, worktree_path, *args, **kwargs)

    monkeypatch.setattr(worktree_mod, "real_activity_for_worker", recording_probe)

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        post_mortem=PostMortemConfig(db_path=str(db_path)),
    )

    with pytest.raises(LiveWorkerRedispatchError) as exc_info:
        create_worktree(
            repo_root,
            branch,
            rework=False,
            recovery={
                "branch_name": branch,
                "status": "dispatched",
                "worker_pid": 999999,
                "worker_process_start_time": 0.0,
                "started_at": now,
            },
            worktrees_dir=tmp_path / "managed",
            sessions_dir=sessions_dir,
            config=config,
        )

    assert probed_paths == [str(foreign_wt)]
    assert exc_info.value.probe_result.endswith("_activity")

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_recovery_adoption_keeps_marker_after_post_gate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "agent/issue-1476-marker-durable"
    _remote, repo_root = _clone_with_pushed_branch(tmp_path, branch)
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), branch)

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    write_worktree_marker(foreign_wt, 99999999, "dead-session")

    fetch_fails = {"enabled": True}
    real_run_captured = run_captured

    def flaky_remote(command: list[str], *args: Any, **kwargs: Any) -> RunResult:
        if fetch_fails["enabled"] and command[:3] == ["git", "fetch", "origin"]:
            return RunResult(
                returncode=128,
                stdout="",
                stderr="fatal: simulated fetch outage",
                error="command exited 128",
            )
        return real_run_captured(command, *args, **kwargs)

    monkeypatch.setattr(worktree_mod, "run_captured", flaky_remote)

    with pytest.raises(RuntimeError, match="Fetch failed"):
        create_worktree(
            repo_root,
            branch,
            rework=False,
            recovery={"branch_name": branch},
            worktrees_dir=tmp_path / "managed",
            sessions_dir=sessions_dir,
        )

    assert read_worktree_marker(foreign_wt) is not None

    fetch_fails["enabled"] = False
    info = create_worktree(
        repo_root,
        branch,
        rework=False,
        recovery={"branch_name": branch},
        worktrees_dir=tmp_path / "managed",
        sessions_dir=sessions_dir,
    )

    assert info.path == foreign_wt
    assert info.foreign_adopted is True

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_recovery_routes_unpushed_branch_at_foreign_path_to_rework(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote.git"
    _init_repo(remote, bare=True)
    repo_root = tmp_path / "repo"
    _clone_repo(remote, repo_root)
    branch = "agent/issue-1476-unpushed"
    _git(repo_root, "branch", branch)
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), branch)

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    write_worktree_marker(foreign_wt, 99999999, "dead-session")

    remote_calls: list[list[str]] = []
    real_run_captured = run_captured

    def recording_remote(command: list[str], *args: Any, **kwargs: Any) -> RunResult:
        remote_calls.append(list(command))
        return real_run_captured(command, *args, **kwargs)

    monkeypatch.setattr(worktree_mod, "run_captured", recording_remote)

    info = create_worktree(
        repo_root,
        branch,
        rework=False,
        recovery={"branch_name": branch},
        worktrees_dir=tmp_path / "managed",
        sessions_dir=sessions_dir,
    )

    assert info.path == foreign_wt
    assert info.foreign_adopted is True
    assert info.reclaimed == "fetch-fallback"
    assert ["git", "ls-remote", "origin", f"refs/heads/{branch}"] in remote_calls
    assert ["git", "fetch", "origin", branch] not in remote_calls

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_recovery_unpushed_branch_at_foreign_path_refused_unmarked(
    tmp_path: Path,
) -> None:
    remote = tmp_path / "remote.git"
    _init_repo(remote, bare=True)
    repo_root = tmp_path / "repo"
    _clone_repo(remote, repo_root)
    branch = "agent/issue-1476-unpushed-refuse"
    _git(repo_root, "branch", branch)
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), branch)

    with pytest.raises(WorktreeForeignWriterError) as exc_info:
        create_worktree(
            repo_root,
            branch,
            rework=False,
            recovery={"branch_name": branch},
            worktrees_dir=tmp_path / "managed",
        )

    assert exc_info.value.worktree_path == foreign_wt
    assert "ownership" in str(exc_info.value)

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")


def test_recovery_resets_diverged_marked_foreign_checkout(tmp_path: Path) -> None:
    branch = "agent/issue-1476-recovery-diverged"
    remote, repo_root = _clone_with_pushed_branch(tmp_path, branch)
    foreign_wt = tmp_path / "operator-worktree"
    _git(repo_root, "worktree", "add", str(foreign_wt), branch)

    (foreign_wt / "local.txt").write_text("dead worker commit\n", encoding="utf-8")
    _git(foreign_wt, "add", "local.txt")
    _git(foreign_wt, "commit", "-m", "dead worker local commit")
    local_sha = _git(foreign_wt, "rev-parse", "HEAD").stdout.strip()
    remote_tip = _push_sibling_commit(remote, tmp_path, branch, "remote.txt")

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    write_worktree_marker(foreign_wt, 99999999, "dead-session")

    info = create_worktree(
        repo_root,
        branch,
        rework=False,
        recovery={"branch_name": branch},
        worktrees_dir=tmp_path / "managed",
        sessions_dir=sessions_dir,
        issue_number=1476,
        config=OrchestratorConfig(),
    )

    assert info.path == foreign_wt
    assert info.foreign_adopted is True
    assert _git(foreign_wt, "rev-parse", "HEAD").stdout.strip() == remote_tip
    assert info.reclaimed is not None
    assert info.reclaimed.startswith("reset-origin:")
    assert info.attempt_snapshot is not None
    assert info.attempt_snapshot.old_tip == local_sha
    assert info.attempt_snapshot.ref_name is not None
    assert _git(repo_root, "rev-parse", info.attempt_snapshot.ref_name).stdout.strip() == local_sha

    _git(repo_root, "worktree", "remove", str(foreign_wt), "--force")
