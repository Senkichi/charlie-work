from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _worktree_fixtures import _git, _init_repo, _seed_staged_addition_bubble
from charlie_work.worktree import (
    ReworkBranchConflictError,
    _clear_declared_scaffolding_collisions,
    _eligible_for_scaffolding_repair,
    _merge_update_rework_branch,
    _modified_paths_overwritten_by_ref,
    _repair_declared_scaffolding_blockers,
    _restore_declared_scaffolding_modifications,
)


def test_merge_update_rework_branch_clears_declared_scaffolding_and_retries(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    (repo_root / "prompts").mkdir()
    (repo_root / "prompts" / "PROMPT.md").write_text("base prompt\n", encoding="utf-8")
    _git(repo_root, "add", "prompts/PROMPT.md")
    _git(repo_root, "commit", "-m", "add tracked prompt to main")

    _git(repo_root, "checkout", "feature")
    (repo_root / "prompts").mkdir()
    (repo_root / "prompts" / "PROMPT.md").write_text("scaffolding prompt\n", encoding="utf-8")
    (repo_root / "scratch-notes.txt").write_text("worker scratch\n", encoding="utf-8")

    result = _merge_update_rework_branch(
        repo_root,
        repo_root,
        "feature",
        "main",
        injected_paths=("prompts/PROMPT.md",),
    )

    assert result is None
    assert (repo_root / "prompts" / "PROMPT.md").read_text(encoding="utf-8") == "base prompt\n"
    assert (repo_root / "work.txt").read_text(encoding="utf-8") == "worker output\n"
    assert (repo_root / "scratch-notes.txt").read_text(encoding="utf-8") == "worker scratch\n"


def test_merge_update_rework_branch_undeclared_blocker_raises_pre_merge(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    (repo_root / "shared.txt").write_text("base version\n", encoding="utf-8")
    _git(repo_root, "add", "shared.txt")
    _git(repo_root, "commit", "-m", "add tracked shared.txt to main")

    _git(repo_root, "checkout", "feature")
    (repo_root / "shared.txt").write_text("worker's own copy\n", encoding="utf-8")

    with pytest.raises(ReworkBranchConflictError) as exc_info:
        _merge_update_rework_branch(repo_root, repo_root, "feature", "main")

    assert exc_info.value.stage == "pre_merge"
    assert "shared.txt" in exc_info.value.conflicted_paths
    assert (repo_root / "shared.txt").read_text(encoding="utf-8") == "worker's own copy\n"


def test_clear_declared_scaffolding_collisions_refuses_venv_paths(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    venv_dir = repo_root / ".venv"
    venv_dir.mkdir()
    marker = venv_dir / "pyvenv.cfg"
    marker.write_text("home = fake\n", encoding="utf-8")

    cleared = _clear_declared_scaffolding_collisions(
        repo_root,
        (".venv/pyvenv.cfg",),
        (".venv",),
        (),
    )

    assert cleared is False
    assert marker.exists()
    assert marker.read_text(encoding="utf-8") == "home = fake\n"

    (repo_root / "prompts").mkdir()
    ordinary = repo_root / "prompts" / "PROMPT.md"
    ordinary.write_text("scaffolding prompt\n", encoding="utf-8")

    cleared_ordinary = _clear_declared_scaffolding_collisions(
        repo_root,
        ("prompts/PROMPT.md",),
        ("prompts/PROMPT.md",),
        (),
    )

    assert cleared_ordinary is True
    assert not ordinary.exists()


def test_merge_update_rework_branch_restores_modified_declared_scaffolding_and_retries(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / ".devin" / "prompts").mkdir(parents=True)
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "base scaffolding v0\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "add scaffolding to ancestor")

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    _git(repo_root, "rm", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "delete scaffolding from main")

    _git(repo_root, "checkout", "feature")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "shim-rewritten content\n", encoding="utf-8"
    )

    result = _merge_update_rework_branch(
        repo_root,
        repo_root,
        "feature",
        "main",
        injected_paths=(".devin/prompts/worker.md",),
    )

    assert result is None
    merge_head_check = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert merge_head_check.returncode != 0
    assert not (repo_root / ".devin" / "prompts" / "worker.md").exists()
    assert (repo_root / "work.txt").read_text(encoding="utf-8") == "worker output\n"


def test_modified_paths_overwritten_by_ref_uses_merge_base_not_ref_directly(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / "base_changes.txt").write_text("ancestor v0\n", encoding="utf-8")
    (repo_root / "branch_only.txt").write_text("ancestor v0\n", encoding="utf-8")
    _git(repo_root, "add", "base_changes.txt", "branch_only.txt")
    _git(repo_root, "commit", "-m", "add ancestor files")

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "branch_only.txt").write_text("feature committed v1\n", encoding="utf-8")
    _git(repo_root, "add", "branch_only.txt")
    _git(repo_root, "commit", "-m", "feature-only change")

    _git(repo_root, "checkout", "main")
    (repo_root / "base_changes.txt").write_text("main committed v1\n", encoding="utf-8")
    _git(repo_root, "add", "base_changes.txt")
    _git(repo_root, "commit", "-m", "base-only change")

    _git(repo_root, "checkout", "feature")
    (repo_root / "base_changes.txt").write_text("locally edited\n", encoding="utf-8")
    (repo_root / "branch_only.txt").write_text("locally edited\n", encoding="utf-8")

    result = _modified_paths_overwritten_by_ref(repo_root, "main")

    assert result == ("base_changes.txt",)
    assert "branch_only.txt" not in result


def test_modified_paths_overwritten_by_ref_excludes_staged_addition(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    _seed_staged_addition_bubble(repo_root)
    (repo_root / "tracked.txt").write_text("locally edited\n", encoding="utf-8")
    (repo_root / "new_file.txt").write_text("locally staged addition\n", encoding="utf-8")
    _git(repo_root, "add", "new_file.txt")

    result = _modified_paths_overwritten_by_ref(repo_root, "main")

    assert result == ("tracked.txt",)
    assert "new_file.txt" not in result


def test_merge_update_rework_branch_undeclared_modified_blocker_raises_pre_merge(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / "shared.txt").write_text("ancestor v0\n", encoding="utf-8")
    (repo_root / ".devin" / "prompts").mkdir(parents=True)
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "ancestor scaffolding v0\n", encoding="utf-8"
    )
    _git(repo_root, "add", "shared.txt", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "add ancestor files")

    _git(repo_root, "checkout", "-b", "feature")
    (repo_root / "work.txt").write_text("worker output\n", encoding="utf-8")
    _git(repo_root, "add", "work.txt")
    _git(repo_root, "commit", "-m", "feature work")

    _git(repo_root, "checkout", "main")
    (repo_root / "shared.txt").write_text("main committed v1\n", encoding="utf-8")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "main scaffolding v1\n", encoding="utf-8"
    )
    _git(repo_root, "add", "shared.txt", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "base changes both files")

    _git(repo_root, "checkout", "feature")
    (repo_root / "shared.txt").write_text("worker's own copy\n", encoding="utf-8")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "shim-rewritten content\n", encoding="utf-8"
    )

    with pytest.raises(ReworkBranchConflictError) as exc_info:
        _merge_update_rework_branch(
            repo_root,
            repo_root,
            "feature",
            "main",
            injected_paths=(".devin/prompts/worker.md",),
        )

    assert exc_info.value.stage == "pre_merge"
    assert "shared.txt" in exc_info.value.conflicted_paths
    assert (repo_root / "shared.txt").read_text(encoding="utf-8") == "worker's own copy\n"
    devin_prompt = repo_root / ".devin" / "prompts" / "worker.md"
    assert devin_prompt.read_text(encoding="utf-8") == "shim-rewritten content\n"


def test_merge_update_rework_branch_undeclared_untracked_blocker_skips_declared_modified(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / ".devin" / "prompts").mkdir(parents=True)
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "ancestor scaffolding v0\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "add ancestor scaffolding")

    _git(repo_root, "checkout", "-b", "feature")

    _git(repo_root, "checkout", "main")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "main scaffolding v1\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")
    (repo_root / "shared.txt").write_text("main version\n", encoding="utf-8")
    _git(repo_root, "add", "shared.txt")
    _git(repo_root, "commit", "-m", "base changes scaffolding and adds shared.txt")

    _git(repo_root, "checkout", "feature")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "shim-rewritten content\n", encoding="utf-8"
    )
    (repo_root / "shared.txt").write_text("worker's own copy\n", encoding="utf-8")

    with pytest.raises(ReworkBranchConflictError) as exc_info:
        _merge_update_rework_branch(
            repo_root,
            repo_root,
            "feature",
            "main",
            injected_paths=(".devin/prompts/worker.md",),
        )

    assert exc_info.value.stage == "pre_merge"
    assert "shared.txt" in exc_info.value.conflicted_paths
    devin_prompt = repo_root / ".devin" / "prompts" / "worker.md"
    assert devin_prompt.read_text(encoding="utf-8") == "shim-rewritten content\n"
    assert (repo_root / "shared.txt").read_text(encoding="utf-8") == "worker's own copy\n"


def test_restore_declared_scaffolding_modifications_discards_staged_edit(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / ".devin" / "prompts").mkdir(parents=True)
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "ancestor scaffolding v0\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "add ancestor scaffolding")

    _git(repo_root, "checkout", "-b", "feature")

    _git(repo_root, "checkout", "main")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "main committed v1\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")
    _git(repo_root, "commit", "-m", "base changes scaffolding")

    _git(repo_root, "checkout", "feature")
    (repo_root / ".devin" / "prompts" / "worker.md").write_text(
        "feature locally staged edit\n", encoding="utf-8"
    )
    _git(repo_root, "add", ".devin/prompts/worker.md")

    result = _merge_update_rework_branch(
        repo_root,
        repo_root,
        "feature",
        "main",
        injected_paths=(".devin/prompts/worker.md",),
    )

    assert result is None
    merge_head_check = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "MERGE_HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert merge_head_check.returncode != 0
    devin_prompt = repo_root / ".devin" / "prompts" / "worker.md"
    assert devin_prompt.read_text(encoding="utf-8") == "main committed v1\n"


def test_restore_declared_scaffolding_modifications_refuses_venv_paths(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    venv_dir = repo_root / ".venv"
    venv_dir.mkdir()
    marker = venv_dir / "pyvenv.cfg"
    marker.write_text("home = committed\n", encoding="utf-8")
    _git(repo_root, "add", ".venv/pyvenv.cfg")
    _git(repo_root, "commit", "-m", "add tracked venv marker")
    marker.write_text("home = locally modified\n", encoding="utf-8")

    restored = _restore_declared_scaffolding_modifications(
        repo_root,
        (".venv/pyvenv.cfg",),
        (".venv",),
        (),
    )

    assert restored is False
    assert marker.read_text(encoding="utf-8") == "home = locally modified\n"

    (repo_root / "prompts").mkdir()
    ordinary = repo_root / "prompts" / "PROMPT.md"
    ordinary.write_text("committed version\n", encoding="utf-8")
    _git(repo_root, "add", "prompts/PROMPT.md")
    _git(repo_root, "commit", "-m", "add ordinary scaffolding")
    ordinary.write_text("locally modified\n", encoding="utf-8")

    restored_ordinary = _restore_declared_scaffolding_modifications(
        repo_root,
        ("prompts/PROMPT.md",),
        ("prompts/PROMPT.md",),
        (),
    )

    assert restored_ordinary is True
    assert ordinary.read_text(encoding="utf-8") == "committed version\n"


def test_eligible_for_scaffolding_repair_gate(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    assert _eligible_for_scaffolding_repair(repo_root, (), ("prompts/PROMPT.md",), ()) is False
    assert (
        _eligible_for_scaffolding_repair(
            repo_root, ("undeclared.txt",), ("prompts/PROMPT.md",), ()
        )
        is False
    )
    assert (
        _eligible_for_scaffolding_repair(repo_root, (".venv/pyvenv.cfg",), (".venv",), ()) is False
    )
    assert (
        _eligible_for_scaffolding_repair(repo_root, ("../outside.txt",), ("../outside.txt",), ())
        is False
    )
    assert (
        _eligible_for_scaffolding_repair(
            repo_root, ("prompts/PROMPT.md",), ("prompts/PROMPT.md",), ()
        )
        is True
    )


def test_repair_declared_scaffolding_blockers_only_modified_class(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / "prompts").mkdir()
    scaffolding = repo_root / "prompts" / "PROMPT.md"
    scaffolding.write_text("committed version\n", encoding="utf-8")
    _git(repo_root, "add", "prompts/PROMPT.md")
    _git(repo_root, "commit", "-m", "add scaffolding")
    scaffolding.write_text("locally modified\n", encoding="utf-8")

    repaired = _repair_declared_scaffolding_blockers(
        repo_root,
        (),
        ("prompts/PROMPT.md",),
        ("prompts/PROMPT.md",),
        (),
    )

    assert repaired is True
    assert scaffolding.read_text(encoding="utf-8") == "committed version\n"


def test_repair_declared_scaffolding_blockers_only_untracked_class(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / "prompts").mkdir()
    shadow = repo_root / "prompts" / "PROMPT.md"
    shadow.write_text("untracked shadow copy\n", encoding="utf-8")

    repaired = _repair_declared_scaffolding_blockers(
        repo_root,
        ("prompts/PROMPT.md",),
        (),
        ("prompts/PROMPT.md",),
        (),
    )

    assert repaired is True
    assert not shadow.exists()


def test_repair_declared_scaffolding_blockers_both_empty_returns_false(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    repaired = _repair_declared_scaffolding_blockers(repo_root, (), (), (), ())

    assert repaired is False
