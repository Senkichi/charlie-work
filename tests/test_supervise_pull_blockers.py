from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Callable

import pytest

from _supervise_fixtures import no_fleet_live_sessions as no_fleet_live_sessions
from charlie_work import layout
from charlie_work.instrumentation import query_events
from charlie_work.subprocess_runner import RunResult, run_captured
from charlie_work.supervise import (
    PullBlockerRepair,
    SelfDeployResult,
    _BLOCKER_NAMES_IN_MESSAGE,
    _pending_sync_marker_path,
    _repair_lossless_pull_blockers,
    _repairable_blocker_path,
    _self_deploy_state_path,
    self_deploy,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_origin(origin_root: Path, *, autocrlf: bool = False) -> None:
    origin_root.mkdir(parents=True, exist_ok=True)
    _git(origin_root, "init", "--initial-branch=main")
    _git(origin_root, "config", "user.email", "test@example.test")
    _git(origin_root, "config", "user.name", "Test User")
    _git(origin_root, "config", "core.autocrlf", "true" if autocrlf else "false")
    (origin_root / "README.md").write_bytes(b"hello\n")
    _git(origin_root, "add", "README.md")
    _git(origin_root, "commit", "-m", "initial commit")


def _clone(origin_root: Path, clone_root: Path, *, autocrlf: bool = False) -> None:
    _git(origin_root.parent, "clone", str(origin_root), str(clone_root))
    _git(clone_root, "config", "user.email", "test@example.test")
    _git(clone_root, "config", "user.name", "Test User")
    _git(clone_root, "config", "core.autocrlf", "true" if autocrlf else "false")


def _counting_git_runner() -> tuple[Callable[..., RunResult], list[list[str]]]:
    calls: list[list[str]] = []

    def runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        calls.append(command)
        return run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)

    return runner, calls


def test_repair_lossless_pull_blockers_clears_both_classes_and_pull_succeeds(
    tmp_path: Path,
) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    (origin_root / "tracked.txt").write_bytes(b"original content\n")
    _git(origin_root, "add", "tracked.txt")
    _git(origin_root, "commit", "-m", "add tracked.txt")
    _clone(origin_root, clone_root)

    (origin_root / "tracked.txt").write_bytes(b"incoming content\n")
    (origin_root / "new_untracked.txt").write_bytes(b"new content\n")
    _git(origin_root, "add", "tracked.txt", "new_untracked.txt")
    _git(origin_root, "commit", "-m", "advance origin")
    _git(clone_root, "fetch", "origin")

    (clone_root / "new_untracked.txt").write_bytes(b"new content\n")
    (clone_root / "tracked.txt").write_bytes(b"incoming content\n")

    repair = _repair_lossless_pull_blockers(clone_root, run_command=run_captured, timeout=30)

    assert repair.cleared == ("new_untracked.txt", "tracked.txt")
    assert repair.retained == ()
    assert repair.acted is True

    pull = subprocess.run(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=clone_root,
        capture_output=True,
        text=True,
    )
    assert pull.returncode == 0, pull.stderr
    assert (clone_root / "tracked.txt").read_bytes() == b"incoming content\n"
    assert (clone_root / "new_untracked.txt").read_bytes() == b"new content\n"


def test_repair_lossless_pull_blockers_mixed_clears_lossless_retains_genuine_conflict(
    tmp_path: Path,
) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    (origin_root / "tracked.txt").write_bytes(b"original content\n")
    (origin_root / "divergent.txt").write_bytes(b"original divergent\n")
    _git(origin_root, "add", "tracked.txt", "divergent.txt")
    _git(origin_root, "commit", "-m", "add tracked files")
    _clone(origin_root, clone_root)

    (origin_root / "tracked.txt").write_bytes(b"incoming content\n")
    (origin_root / "divergent.txt").write_bytes(b"incoming divergent v2\n")
    (origin_root / "new_untracked.txt").write_bytes(b"new content\n")
    _git(origin_root, "add", "tracked.txt", "divergent.txt", "new_untracked.txt")
    _git(origin_root, "commit", "-m", "advance origin")
    _git(clone_root, "fetch", "origin")

    (clone_root / "new_untracked.txt").write_bytes(b"new content\n")
    (clone_root / "tracked.txt").write_bytes(b"incoming content\n")
    (clone_root / "divergent.txt").write_bytes(b"local unique edit, not incoming\n")

    repair = _repair_lossless_pull_blockers(clone_root, run_command=run_captured, timeout=30)

    assert repair.cleared == ("new_untracked.txt", "tracked.txt")
    assert repair.retained == ("divergent.txt",)
    assert (clone_root / "divergent.txt").read_bytes() == b"local unique edit, not incoming\n"


def test_repair_lossless_pull_blockers_diverged_clears_nothing(tmp_path: Path) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    (origin_root / "tracked.txt").write_bytes(b"original content\n")
    _git(origin_root, "add", "tracked.txt")
    _git(origin_root, "commit", "-m", "add tracked.txt")
    _clone(origin_root, clone_root)

    (origin_root / "tracked.txt").write_bytes(b"incoming content\n")
    _git(origin_root, "add", "tracked.txt")
    _git(origin_root, "commit", "-m", "advance origin")
    _git(clone_root, "fetch", "origin")

    (clone_root / "local_only.txt").write_bytes(b"local commit content\n")
    _git(clone_root, "add", "local_only.txt")
    _git(clone_root, "commit", "-m", "local-only commit")

    (clone_root / "tracked.txt").write_bytes(b"incoming content\n")

    runner, calls = _counting_git_runner()
    repair = _repair_lossless_pull_blockers(clone_root, run_command=runner, timeout=30)

    assert repair == PullBlockerRepair()
    assert len(calls) == 3
    assert calls[0] == ["git", "rev-parse", "HEAD"]
    assert calls[1] == ["git", "rev-parse", "origin/main"]
    assert calls[2][:3] == ["git", "merge-base", "--is-ancestor"]
    assert (clone_root / "tracked.txt").read_bytes() == b"incoming content\n"


def test_repair_lossless_pull_blockers_up_to_date_clears_nothing(tmp_path: Path) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    _clone(origin_root, clone_root)

    runner, calls = _counting_git_runner()
    repair = _repair_lossless_pull_blockers(clone_root, run_command=runner, timeout=30)

    assert repair == PullBlockerRepair()
    assert calls == [
        ["git", "rev-parse", "HEAD"],
        ["git", "rev-parse", "origin/main"],
    ]


def test_repair_lossless_pull_blockers_crlf_worktree_matches_lf_blob(tmp_path: Path) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root, autocrlf=False)
    _clone(origin_root, clone_root, autocrlf=True)

    (origin_root / "crlf_target.txt").write_bytes(b"line one\nline two\n")
    _git(origin_root, "add", "crlf_target.txt")
    _git(origin_root, "commit", "-m", "advance origin with LF file")
    _git(clone_root, "fetch", "origin")

    (clone_root / "crlf_target.txt").write_bytes(b"line one\r\nline two\r\n")

    repair = _repair_lossless_pull_blockers(clone_root, run_command=run_captured, timeout=30)

    assert repair.cleared == ("crlf_target.txt",)
    assert repair.retained == ()
    assert not (clone_root / "crlf_target.txt").exists()


def test_repair_lossless_pull_blockers_staged_unique_work_is_retained(tmp_path: Path) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    (origin_root / "staged.txt").write_bytes(b"ancestor\n")
    _git(origin_root, "add", "staged.txt")
    _git(origin_root, "commit", "-m", "add staged.txt")
    _clone(origin_root, clone_root)

    (origin_root / "staged.txt").write_bytes(b"incoming staged content\n")
    _git(origin_root, "add", "staged.txt")
    _git(origin_root, "commit", "-m", "advance origin")
    _git(clone_root, "fetch", "origin")

    (clone_root / "staged.txt").write_bytes(b"staged unique work\n")
    _git(clone_root, "add", "staged.txt")
    (clone_root / "staged.txt").write_bytes(b"incoming staged content\n")

    repair = _repair_lossless_pull_blockers(clone_root, run_command=run_captured, timeout=30)

    assert repair.cleared == ()
    assert repair.retained == ("staged.txt",)
    staged_index_content = subprocess.run(
        ["git", "show", ":staged.txt"],
        cwd=clone_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert staged_index_content == "staged unique work\n"


def test_repairable_blocker_path_refuses_venv_and_escaping_paths(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    assert _repairable_blocker_path(repo_root, ".venv/pyvenv.cfg") is False
    assert _repairable_blocker_path(repo_root, ".venv/Lib/site-packages/foo.py") is False
    assert _repairable_blocker_path(repo_root, "../outside.txt") is False
    assert _repairable_blocker_path(repo_root, "ordinary.txt") is True


def test_repair_lossless_pull_blockers_refuses_venv_path_even_when_lossless(
    tmp_path: Path,
) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    _clone(origin_root, clone_root)

    (origin_root / ".venv").mkdir()
    (origin_root / ".venv" / "marker.txt").write_bytes(b"venv marker\n")
    _git(origin_root, "add", ".venv/marker.txt")
    _git(origin_root, "commit", "-m", "advance origin with venv marker")
    _git(clone_root, "fetch", "origin")

    (clone_root / ".venv").mkdir()
    (clone_root / ".venv" / "marker.txt").write_bytes(b"venv marker\n")

    repair = _repair_lossless_pull_blockers(clone_root, run_command=run_captured, timeout=30)

    assert repair.cleared == ()
    assert repair.retained == (".venv/marker.txt",)
    assert (clone_root / ".venv" / "marker.txt").read_bytes() == b"venv marker\n"


def test_pull_blocker_repair_describe_and_acted() -> None:
    empty = PullBlockerRepair()
    assert empty.acted is False
    assert empty.describe() == ""

    cleared_only = PullBlockerRepair(cleared=("a.txt", "b.txt"))
    assert cleared_only.acted is True
    description = cleared_only.describe()
    assert "a.txt" in description
    assert "b.txt" in description
    assert "auto-cleared" in description

    mixed = PullBlockerRepair(cleared=("a.txt",), retained=("c.txt",))
    assert mixed.acted is True
    mixed_description = mixed.describe()
    assert "a.txt" in mixed_description
    assert "c.txt" in mixed_description
    assert "still need a human" in mixed_description

    retained_only = PullBlockerRepair(retained=("d.txt",))
    assert retained_only.acted is False
    assert "d.txt" in retained_only.describe()


def test_pull_blocker_repair_describe_bounds_long_path_lists() -> None:
    many = tuple(f"f{i:02d}.txt" for i in range(25))
    description = PullBlockerRepair(cleared=many).describe()

    assert "25" in description, "the full count must survive truncation"
    assert "f00.txt" in description
    assert f"f{_BLOCKER_NAMES_IN_MESSAGE - 1:02d}.txt" in description
    assert f"f{_BLOCKER_NAMES_IN_MESSAGE:02d}.txt" not in description, "not truncated"
    assert f"+{25 - _BLOCKER_NAMES_IN_MESSAGE} more" in description

    exact = tuple(f"g{i:02d}.txt" for i in range(_BLOCKER_NAMES_IN_MESSAGE))
    exact_description = PullBlockerRepair(retained=exact).describe()
    assert f"g{_BLOCKER_NAMES_IN_MESSAGE - 1:02d}.txt" in exact_description
    assert "more" not in exact_description


def test_self_deploy_end_to_end_repairs_lossless_blocker_and_retries_pull(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    _clone(origin_root, clone_root)

    (origin_root / "new_untracked.txt").write_bytes(b"new content\n")
    _git(origin_root, "add", "new_untracked.txt")
    _git(origin_root, "commit", "-m", "advance origin")
    _git(clone_root, "fetch", "origin")

    (clone_root / "new_untracked.txt").write_bytes(b"new content\n")

    result = self_deploy(clone_root, run_command=run_captured)

    assert result.ok is True
    assert result.pulled is True
    assert (clone_root / "new_untracked.txt").read_bytes() == b"new content\n"

    cleared_events = query_events(
        _self_deploy_state_path(clone_root), kind="self_deploy_blockers_cleared"
    )
    assert len(cleared_events) == 1, "successful repair must still be recorded"
    payload = cleared_events[0]["payload"]
    assert payload["cleared"] == ["new_untracked.txt"]
    assert payload["retained"] == []
    assert payload["merge_ok_after_retry"] is True


def test_self_deploy_defers_without_advancing_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "charlie_work.fleet_registry.count_fleet_live_sessions",
        lambda _fleet_dir_override: (1, []),
    )
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    _clone(origin_root, clone_root)
    before_sha = _git(clone_root, "rev-parse", "HEAD").stdout.strip()

    (origin_root / "uv.lock").write_bytes(b"lockfile-v2\n")
    _git(origin_root, "add", "uv.lock")
    _git(origin_root, "commit", "-m", "raise dep floor")
    origin_sha = _git(origin_root, "rev-parse", "HEAD").stdout.strip()

    result = self_deploy(clone_root, run_command=run_captured)

    assert result.deferred is True
    assert result.head_changed is False
    assert result.from_sha == before_sha
    assert result.to_sha == origin_sha
    after_sha = _git(clone_root, "rev-parse", "HEAD").stdout.strip()
    assert after_sha == before_sha, (
        f"deferred deploy advanced HEAD anyway: {before_sha} -> {after_sha}"
    )
    marker_path = _pending_sync_marker_path(layout.default_state_root(clone_root))
    assert marker_path.exists()
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["from_sha"] == before_sha
    assert marker["to_sha"] == origin_sha


def test_self_deploy_head_ahead_of_origin_main_is_stable_noop(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    _clone(origin_root, clone_root)

    (clone_root / "local_only.txt").write_bytes(b"local work\n")
    _git(clone_root, "add", "local_only.txt")
    _git(clone_root, "commit", "-m", "local-only commit")
    ahead_sha = _git(clone_root, "rev-parse", "HEAD").stdout.strip()
    origin_sha = _git(clone_root, "rev-parse", "origin/main").stdout.strip()

    runner, calls = _counting_git_runner()
    result = self_deploy(clone_root, run_command=runner)

    assert result == SelfDeployResult(
        ok=True,
        pulled=True,
        changed=False,
        synced=False,
        head_changed=False,
        from_sha=ahead_sha,
        to_sha=origin_sha,
        message="already up to date",
    )
    assert any(c[:3] == ["git", "merge-base", "--is-ancestor"] for c in calls)
    assert not any(c[:2] == ["git", "diff"] for c in calls)
    assert not any(c[:2] == ["git", "merge"] for c in calls)
    assert not any(c[:2] == ["uv", "sync"] for c in calls)
    assert _git(clone_root, "rev-parse", "HEAD").stdout.strip() == ahead_sha
    assert not _pending_sync_marker_path(layout.default_state_root(clone_root)).exists()


def test_self_deploy_records_nothing_cleared_when_no_repair_was_needed(
    tmp_path: Path, no_fleet_live_sessions: None
) -> None:
    origin_root = tmp_path / "origin"
    clone_root = tmp_path / "clone"
    _init_origin(origin_root)
    _clone(origin_root, clone_root)

    (origin_root / "clean.txt").write_bytes(b"clean\n")
    _git(origin_root, "add", "clean.txt")
    _git(origin_root, "commit", "-m", "advance origin")
    _git(clone_root, "fetch", "origin")

    result = self_deploy(clone_root, run_command=run_captured)

    assert result.ok is True
    assert (
        query_events(_self_deploy_state_path(clone_root), kind="self_deploy_blockers_cleared")
        == []
    )
