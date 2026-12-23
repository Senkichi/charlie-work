from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from _cli_fixtures import _make_repo
from charlie_work import cli
from charlie_work.dirty_tree import DirtyTreeReport
from charlie_work.quiesce import QuiesceReport
from charlie_work.state_migration import (
    MigrationChild,
    MigrationOutcome,
    MigrationPlan,
)


def _refuse_to_call(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("must not be called on this path")


def _fake_migration_plan(tmp_path: Path, *, blocked: bool = False) -> MigrationPlan:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    if blocked:
        child = MigrationChild(
            name="dispatches",
            src_path=src_root / "dispatches",
            dst_path=dst_root / "dispatches",
            disposition="blocked",
            reasons=("2 registered git worktrees nested inside this child: a, b",),
            remediation=(f'git -C "{tmp_path}" worktree move "a" "{dst_root / "a"}"',),
        )
        return MigrationPlan(src_root=src_root, dst_root=dst_root, children=(child,))
    child = MigrationChild(
        name="issues",
        src_path=src_root / "issues",
        dst_path=dst_root / "issues",
        disposition="move",
    )
    return MigrationPlan(src_root=src_root, dst_root=dst_root, children=(child,))


def _migrate_args(repo: Path, *extra: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(["--repo", str(repo), "migrate-state-dir", *extra])


def _clean_tree(**_kwargs: Any) -> DirtyTreeReport:
    return DirtyTreeReport(ok=True, dirty_paths=())


def test_migrate_state_dir_parser_defaults_plan_only_and_apply_flips_it() -> None:
    parser = cli.build_parser()

    plan_only = parser.parse_args(["migrate-state-dir"])
    assert plan_only.apply is False
    assert plan_only.src is None
    assert plan_only.dst is None
    assert plan_only.quiesce_patterns is None
    assert plan_only.allow_dirty is False

    applied = parser.parse_args(["migrate-state-dir", "--apply"])
    assert applied.apply is True

    allow_dirty = parser.parse_args(["migrate-state-dir", "--apply", "--allow-dirty"])
    assert allow_dirty.allow_dirty is True


def test_migrate_state_dir_src_equals_dst_reports_already_migrated_without_planning(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    args = _migrate_args(repo)

    result = cli.run_migrate_state_dir_command(args, planner=_refuse_to_call)

    assert result.ok is True
    assert "already migrated" in result.message
    assert result.data["already_migrated"] is True

    expected = (repo / ".var" / "charlie-work").resolve()
    assert Path(result.data["src_root"]) == expected
    assert Path(result.data["dst_root"]) == expected


def test_migrate_state_dir_overridden_runtime_state_dir_derives_distinct_roots(
    tmp_path: Path,
) -> None:
    repo = tmp_path
    (repo / ".git").mkdir()
    legacy = repo / "legacy-orchestrator-state"
    legacy.mkdir()
    (legacy / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    (repo / "orchestrator.config.yaml").write_text(
        "runtime:\n  state_dir: legacy-orchestrator-state\n", encoding="utf-8"
    )
    args = _migrate_args(repo)
    captured: dict[str, Path] = {}

    def _capture_and_plan(*, repo_root: Path, src_root: Path, dst_root: Path) -> MigrationPlan:
        captured["src_root"] = src_root
        captured["dst_root"] = dst_root
        return _fake_migration_plan(tmp_path)

    result = cli.run_migrate_state_dir_command(args, planner=_capture_and_plan)

    expected_src = legacy.resolve()
    expected_dst = (repo / ".var" / "charlie-work").resolve()
    assert captured["src_root"] == expected_src
    assert captured["dst_root"] == expected_dst
    assert captured["src_root"] != captured["dst_root"]
    assert "already_migrated" not in result.data


def test_migrate_state_dir_apply_refuses_without_any_quiesce_pattern(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(repo, "--src", str(src), "--dst", str(dst), "--apply")

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        actuator=_refuse_to_call,
    )

    assert result.ok is False
    assert "no --quiesce-pattern given" in result.message


def test_migrate_state_dir_apply_refuses_when_quiesce_not_ok(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    not_quiescent = QuiesceReport(
        ok=False,
        matched=(),
        excluded_pids=frozenset(),
        summary="NOT quiescent: 1 matching process(es)",
    )

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: not_quiescent,
        actuator=_refuse_to_call,
    )

    assert result.ok is False
    assert "fleet is not quiescent" in result.message
    assert "NOT quiescent: 1 matching process(es)" in result.message


def test_migrate_state_dir_apply_refuses_when_plan_has_blocked_children(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    plan = _fake_migration_plan(tmp_path, blocked=True)
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: plan,
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=_clean_tree,
    )

    assert result.ok is False
    (blocked_child,) = plan.blocked
    assert blocked_child.name in result.message
    for reason in blocked_child.reasons:
        assert reason in result.message
    for step in blocked_child.remediation:
        assert step in result.message


def test_migrate_state_dir_dry_run_succeeds_even_when_quiesce_not_ok(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo, "--src", str(src), "--dst", str(dst), "--quiesce-pattern", "fleet supervise"
    )
    assert args.apply is False
    not_quiescent = QuiesceReport(
        ok=False,
        matched=(),
        excluded_pids=frozenset(),
        summary="NOT quiescent: 1 matching process(es)",
    )

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: not_quiescent,
        actuator=_refuse_to_call,
    )

    assert result.ok is True
    assert "NOT quiescent" in result.message


def test_migrate_state_dir_dry_run_flag_overrides_apply_and_never_actuates(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(repo, "--src", str(src), "--dst", str(dst), "--apply", "--dry-run")

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        actuator=_refuse_to_call,
    )

    assert result.ok is True
    assert "--apply ignored" in result.message


def test_migrate_state_dir_apply_happy_path_actuates_when_quiescent(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")
    outcome = MigrationOutcome(ok=True, moved=("issues",), rewritten_paths=7)

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=_clean_tree,
        actuator=lambda plan_arg: outcome,
    )

    assert result.ok is True
    assert "moved 1 children" in result.message
    assert result.data["rewritten_paths"] == 7
    assert "rewrote 7 embedded paths" in result.message


def test_migrate_state_dir_apply_reports_zero_rewrites_in_message(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")
    outcome = MigrationOutcome(ok=True, moved=("issues",), rewritten_paths=0)

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=_clean_tree,
        actuator=lambda plan_arg: outcome,
    )

    assert result.ok is True
    assert result.data["rewritten_paths"] == 0
    assert "rewrote 0 embedded paths" in result.message


def test_migrate_state_dir_apply_rewrite_failure_surfaces_in_data_and_message(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")
    outcome = MigrationOutcome(
        ok=False,
        moved=("issues",),
        rewritten_paths=0,
        error="children moved but state.json path rewrite failed: missing target",
    )

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=_clean_tree,
        actuator=lambda plan_arg: outcome,
    )

    assert result.ok is False
    assert result.data["rewritten_paths"] == 0
    assert result.data["applied"] is False
    assert "migration failed after 1 moved" in result.message
    assert "path rewrite failed" in result.message
    assert "missing target" in result.message


def test_migrate_state_dir_apply_refuses_when_working_tree_is_dirty(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")
    dirty = DirtyTreeReport(ok=True, dirty_paths=("src/charlie_work/state_migration.py",))

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=lambda **kwargs: dirty,
        actuator=_refuse_to_call,
    )

    assert result.ok is False
    assert "refusing to apply" in result.message
    assert "tracked working tree differs from HEAD" in result.message
    assert "src/charlie_work/state_migration.py" in result.message
    assert "--allow-dirty" in result.message
    assert result.data["applied"] is False


def test_migrate_state_dir_apply_refuses_when_dirty_tree_probe_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--quiesce-pattern",
        "fleet supervise",
    )
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")
    probe_failed = DirtyTreeReport(
        ok=False, error="could not check working tree cleanliness: git status failed"
    )

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=lambda **kwargs: probe_failed,
        actuator=_refuse_to_call,
    )

    assert result.ok is False
    assert "refusing to apply" in result.message
    assert "could not check working tree cleanliness" in result.message
    assert result.data["applied"] is False


def test_migrate_state_dir_apply_allow_dirty_overrides_clean_tree_gate(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(
        repo,
        "--src",
        str(src),
        "--dst",
        str(dst),
        "--apply",
        "--allow-dirty",
        "--quiesce-pattern",
        "fleet supervise",
    )
    quiescent = QuiesceReport(ok=True, matched=(), excluded_pids=frozenset(), summary="quiescent")
    dirty = DirtyTreeReport(ok=True, dirty_paths=("src/charlie_work/state_migration.py",))
    outcome = MigrationOutcome(ok=True, moved=("issues",))

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        quiescence_checker=lambda **kwargs: quiescent,
        dirty_tree_checker=lambda **kwargs: dirty,
        actuator=lambda plan_arg: outcome,
    )

    assert result.ok is True
    assert "moved 1 children" in result.message


def test_migrate_state_dir_plan_only_does_not_check_dirty_tree(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src, dst = tmp_path / "src-state", tmp_path / "dst-state"
    args = _migrate_args(repo, "--src", str(src), "--dst", str(dst))
    assert args.apply is False

    result = cli.run_migrate_state_dir_command(
        args,
        planner=lambda **kwargs: _fake_migration_plan(tmp_path),
        dirty_tree_checker=lambda **kwargs: DirtyTreeReport(
            ok=True, dirty_paths=("src/charlie_work/state_migration.py",)
        ),
        actuator=_refuse_to_call,
    )

    assert result.ok is True
    assert "plan only" in result.message
