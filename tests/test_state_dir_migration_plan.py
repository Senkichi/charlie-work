from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from _state_dir_migration_fixtures import DST_ROOT, REPO_ROOT, SRC_ROOT
from charlie_work.state_migration import (
    gather_migration_inputs,
    plan_state_dir_migration,
)


def test_plan_nested_registration_two_levels_deep_in_differently_named_child() -> None:
    dispatches = SRC_ROOT / "dispatches"
    pr_1384 = dispatches / "reviews" / "pr-1384"
    pr_1395 = dispatches / "reviews" / "pr-1395"

    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[dispatches],
        dst_names=[],
        registered_worktrees=[pr_1384, pr_1395],
    )

    assert len(plan.children) == 1
    child = plan.children[0]
    assert child.blocked
    assert child.reasons == (
        f"2 registered git worktrees nested inside this child: {pr_1384}, {pr_1395}",
    )
    assert child.remediation == (
        f'git -C "{REPO_ROOT}" worktree move "{pr_1384}" '
        f'"{DST_ROOT / "dispatches" / "reviews" / "pr-1384"}"',
        f'git -C "{REPO_ROOT}" worktree move "{pr_1395}" '
        f'"{DST_ROOT / "dispatches" / "reviews" / "pr-1395"}"',
    )


def test_plan_nested_registration_is_child_itself_targets_child_dst_path() -> None:
    worktrees = SRC_ROOT / "worktrees"

    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[worktrees],
        dst_names=[],
        registered_worktrees=[worktrees],
    )

    child = plan.children[0]
    assert child.blocked
    assert child.remediation == (
        f'git -C "{REPO_ROOT}" worktree move "{worktrees}" "{DST_ROOT / "worktrees"}"',
    )


def test_plan_no_registration_nested_leaves_child_movable() -> None:
    issues = SRC_ROOT / "issues"
    unrelated = SRC_ROOT.parent / "some-other-repo-worktree"

    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[issues],
        dst_names=[],
        registered_worktrees=[unrelated],
    )

    child = plan.children[0]
    assert child.movable
    assert child.reasons == ()
    assert child.remediation == ()


def test_plan_nested_registration_deeper_than_one_level_keeps_full_relative_path() -> None:
    child = SRC_ROOT / "dispatches"
    reg = child / "reviews" / "pr-1384"
    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[child],
        dst_names=[],
        registered_worktrees=[reg],
    )
    (blocked,) = plan.blocked
    expected_target = DST_ROOT / "dispatches" / "reviews" / "pr-1384"
    assert blocked.remediation == (
        f'git -C "{REPO_ROOT}" worktree move "{reg}" "{expected_target}"',
    )


def test_plan_name_collision_blocks_with_case_insensitive_match() -> None:
    events_db = SRC_ROOT / "events.db"

    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[events_db],
        dst_names=["EVENTS.DB"],
        registered_worktrees=[],
    )

    child = plan.children[0]
    assert child.blocked
    assert child.reasons == (
        f"name 'events.db' already exists in the destination at {DST_ROOT / 'events.db'}",
    )
    assert child.remediation == ()


def test_plan_name_collision_case_sensitive_miss_stays_movable() -> None:
    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[SRC_ROOT / "issues"],
        dst_names=["prs"],
        registered_worktrees=[],
    )
    assert plan.children[0].movable


def test_plan_blocked_for_both_reasons_at_once() -> None:
    dispatches = SRC_ROOT / "dispatches"
    nested = dispatches / "reviews" / "pr-1384"

    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[dispatches],
        dst_names=["dispatches"],
        registered_worktrees=[nested],
    )

    child = plan.children[0]
    assert child.blocked
    assert len(child.reasons) == 2
    assert "registered git worktree" in child.reasons[0]
    assert "already exists in the destination" in child.reasons[1]
    assert len(child.remediation) == 1


def test_plan_atomic_group_blocks_all_members_when_main_file_collides() -> None:
    names = ["events.db", "events.db-wal", "events.db-shm"]
    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[SRC_ROOT / name for name in names],
        dst_names=["events.db"],
        registered_worktrees=[],
    )

    assert len(plan.blocked) == 3
    by_name = {child.name: child for child in plan.children}

    main = by_name["events.db"]
    assert main.blocked
    assert main.group == ("events.db", "events.db-shm", "events.db-wal")

    for side_name in ("events.db-wal", "events.db-shm"):
        side = by_name[side_name]
        assert side.blocked
        assert side.group == main.group
        assert any(
            reason.startswith("grouped with events.db, which is blocked:")
            for reason in side.reasons
        ), side.reasons


def test_plan_atomic_group_lone_side_file_without_main_is_not_grouped() -> None:
    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[SRC_ROOT / "orphan.db-wal"],
        dst_names=[],
        registered_worktrees=[],
    )
    child = plan.children[0]
    assert child.movable
    assert child.group == ()


def test_plan_atomic_group_all_movable_still_tagged_with_group() -> None:
    names = ["events.db", "events.db-wal", "events.db-shm"]
    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[SRC_ROOT / name for name in names],
        dst_names=[],
        registered_worktrees=[],
    )
    assert len(plan.movable) == 3
    for child in plan.children:
        assert child.group == ("events.db", "events.db-shm", "events.db-wal")


def test_plan_clean_scenario_all_children_movable() -> None:
    names = ["issues", "prs", "logs", "sessions", "cross-family"]
    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=[SRC_ROOT / name for name in names],
        dst_names=[],
        registered_worktrees=[],
    )
    assert len(plan.movable) == len(names)
    assert plan.blocked == ()
    assert plan.ok is True
    assert plan.error is None


def test_plan_ground_truth_job_cannon_scenario_30_movable_4_blocked() -> None:
    dispatches = SRC_ROOT / "dispatches"
    pr_1384 = dispatches / "reviews" / "pr-1384"
    pr_1395 = dispatches / "reviews" / "pr-1395"

    plain_names = [f"child-{i:02d}" for i in range(1, 31)]
    assert len(plain_names) == 30

    special_names = ["dispatches", "events.db", "events.db-wal", "events.db-shm"]
    all_names = special_names + plain_names
    assert len(all_names) == 34

    src_children = [SRC_ROOT / name for name in all_names]

    plan = plan_state_dir_migration(
        repo_root=REPO_ROOT,
        src_root=SRC_ROOT,
        dst_root=DST_ROOT,
        src_children=src_children,
        dst_names=["dispatches", "events.db"],
        registered_worktrees=[pr_1384, pr_1395],
    )

    assert len(plan.children) == 34
    assert len(plan.movable) == 30
    assert len(plan.blocked) == 4

    blocked_names = {child.name for child in plan.blocked}
    assert blocked_names == {"dispatches", "events.db", "events.db-wal", "events.db-shm"}

    by_name = {child.name: child for child in plan.children}
    dispatches_child = by_name["dispatches"]
    assert len(dispatches_child.reasons) == 2
    assert "2 registered git worktrees nested inside this child" in dispatches_child.reasons[0]
    assert "already exists in the destination" in dispatches_child.reasons[1]

    expected_move_1384 = (
        f'git -C "{REPO_ROOT}" worktree move "{pr_1384}" '
        f'"{DST_ROOT / "dispatches" / "reviews" / "pr-1384"}"'
    )
    expected_move_1395 = (
        f'git -C "{REPO_ROOT}" worktree move "{pr_1395}" '
        f'"{DST_ROOT / "dispatches" / "reviews" / "pr-1395"}"'
    )
    assert expected_move_1384 in dispatches_child.remediation
    assert expected_move_1395 in dispatches_child.remediation

    for side_name in ("events.db-wal", "events.db-shm"):
        assert any(
            reason.startswith("grouped with events.db, which is blocked:")
            for reason in by_name[side_name].reasons
        )

    for name in plain_names:
        plain_child = by_name[name]
        assert plain_child.movable
        assert plain_child.group == ()


def test_plan_blocks_child_whose_source_is_outside_src_root(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()
    outsider = tmp_path / "elsewhere" / "secrets"
    outsider.parent.mkdir()
    outsider.mkdir()

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[outsider],
        dst_names=[],
        registered_worktrees=[],
    )

    assert [child.name for child in plan.blocked] == ["secrets"]
    assert any("not inside the source root" in reason for reason in plan.blocked[0].reasons)


def test_plan_blocks_dotdot_child_that_climbs_out_of_dst_root(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    src_root.mkdir()

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[src_root / ".."],
        dst_names=[],
        registered_worktrees=[],
    )

    assert len(plan.blocked) == 1
    assert any("escapes the destination root" in r for r in plan.blocked[0].reasons)


def test_gather_migration_inputs_missing_src_root_is_ok_with_zero_children(
    tmp_path: Path,
) -> None:
    src_root = tmp_path / "does-not-exist"
    dst_root = tmp_path / "dst"

    plan = gather_migration_inputs(repo_root=tmp_path, src_root=src_root, dst_root=dst_root)

    assert plan.ok is True
    assert plan.error is None
    assert plan.children == ()
    assert plan.src_root == src_root
    assert plan.dst_root == dst_root


def test_gather_migration_inputs_git_listing_failure_returns_error_not_exception(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "not-a-git-repo"
    repo_root.mkdir()
    src_root = tmp_path / "src-state"
    src_root.mkdir()
    (src_root / "issues").mkdir()
    dst_root = tmp_path / "dst-state"

    plan = gather_migration_inputs(repo_root=repo_root, src_root=src_root, dst_root=dst_root)

    assert plan.ok is False
    assert plan.children == ()
    assert plan.error is not None
    assert "could not list registered git worktrees" in plan.error


def test_gather_migration_inputs_missing_dst_root_treated_as_no_existing_entries(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo_root, check=True)

    src_root = tmp_path / "src-state"
    src_root.mkdir()
    (src_root / "issues").mkdir()
    dst_root = tmp_path / "dst-state-not-created-yet"

    plan = gather_migration_inputs(repo_root=repo_root, src_root=src_root, dst_root=dst_root)

    assert plan.ok is True
    assert plan.error is None
    assert len(plan.children) == 1
    assert plan.children[0].movable


def test_gather_migration_inputs_fails_closed_on_entry_without_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    src_root = tmp_path / "src-state"
    src_root.mkdir()
    (src_root / "dispatches").mkdir()
    dst_root = tmp_path / "dst-state"

    monkeypatch.setattr(
        "charlie_work.state_migration._list_worktrees_porcelain",
        lambda repo_root: ([{"worktree": "C:/not/a/Path/object"}], None),
    )

    plan = gather_migration_inputs(repo_root=repo_root, src_root=src_root, dst_root=dst_root)

    assert plan.ok is False
    assert plan.children == ()
    assert plan.error is not None
    assert "no usable path" in plan.error
