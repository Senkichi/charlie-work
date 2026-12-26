from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from charlie_work.state import StateLockBusy
from charlie_work.state_migration import (
    StateRewriteResult,
    _rewrite_state_json_paths,
    _try_rewrite_path_string,
    _walk_and_rewrite,
    apply_state_dir_migration,
    plan_state_dir_migration,
)


def test_try_rewrite_path_string_non_path_string_is_not_a_hit() -> None:
    src = Path("C:/repos/x/.var/old")
    dst = Path("C:/repos/x/.var/new")
    result, count, error = _try_rewrite_path_string("not-a-path", src, dst)
    assert result == "not-a-path"
    assert count == 0
    assert error is None


def test_try_rewrite_path_string_issue_title_containing_prefix_is_not_a_hit(
    tmp_path: Path,
) -> None:
    src = tmp_path / "old-state"
    dst = tmp_path / "new-state"
    src.mkdir()
    dst.mkdir()
    title = f"Fix bug in {src} module"
    result, count, error = _try_rewrite_path_string(title, src, dst)
    assert result == title
    assert count == 0
    assert error is None


def test_try_rewrite_path_string_sibling_prefix_is_not_a_hit(tmp_path: Path) -> None:
    src = tmp_path / "old-state"
    dst = tmp_path / "new-state"
    src.mkdir()
    dst.mkdir()
    sibling = src.parent / "old-state-backup"
    sibling.mkdir()
    candidate = str(sibling / "file.txt")
    result, count, error = _try_rewrite_path_string(candidate, src, dst)
    assert result == candidate
    assert count == 0
    assert error is None


def test_walk_and_rewrite_preserves_non_string_values() -> None:
    src = Path("C:/repos/x/.var/old")
    dst = Path("C:/repos/x/.var/new")
    data: dict[str, Any] = {
        "count": 42,
        "ratio": 3.14,
        "flag": True,
        "nothing": None,
        "title": "some issue title",
    }
    new_data, count, error = _walk_and_rewrite(data, src, dst)
    assert error is None
    assert count == 0
    assert new_data == data


def test_walk_and_rewrite_does_not_touch_dict_keys(tmp_path: Path) -> None:
    src = tmp_path / "old-state"
    dst = tmp_path / "new-state"
    src.mkdir()
    dst.mkdir()
    target_file = src / "dispatches" / "prompt.md"
    target_file.parent.mkdir(parents=True)
    target_file.write_text("x")
    dst_target = dst / "dispatches" / "prompt.md"
    dst_target.parent.mkdir(parents=True)
    dst_target.write_text("x")
    data = {"old-state": str(target_file)}
    new_data, count, error = _walk_and_rewrite(data, src, dst)
    assert error is None
    assert count == 1
    assert "old-state" in new_data
    assert new_data["old-state"] == str(dst_target)


def test_walk_and_rewrite_rewrites_path_strings_inside_non_empty_list(tmp_path: Path) -> None:
    src = tmp_path / "old-state"
    dst = tmp_path / "new-state"
    src.mkdir()
    dst.mkdir()
    reviews_dir_1 = src / "dispatches" / "reviews" / "pr-1"
    reviews_dir_2 = src / "dispatches" / "reviews" / "pr-2"
    reviews_dir_1.mkdir(parents=True)
    reviews_dir_2.mkdir(parents=True)
    dst_reviews_dir_1 = dst / "dispatches" / "reviews" / "pr-1"
    dst_reviews_dir_2 = dst / "dispatches" / "reviews" / "pr-2"
    dst_reviews_dir_1.mkdir(parents=True)
    dst_reviews_dir_2.mkdir(parents=True)
    data = {
        "version": 1,
        "events": [
            {
                "kind": "review_checkout_removal_failed",
                "data": {"reviews_dir": str(reviews_dir_1)},
            },
            {
                "kind": "review_checkout_removal_failed",
                "data": {"reviews_dir": str(reviews_dir_2)},
            },
        ],
    }
    new_data, count, error = _walk_and_rewrite(data, src, dst)
    assert error is None
    assert count == 2
    events = new_data["events"]
    assert len(events) == 2
    assert events[0]["data"]["reviews_dir"] == str(dst_reviews_dir_1)
    assert events[1]["data"]["reviews_dir"] == str(dst_reviews_dir_2)
    assert events[0]["kind"] == "review_checkout_removal_failed"


def test_walk_and_rewrite_list_branch_propagates_rewrite_failure(tmp_path: Path) -> None:
    src = tmp_path / "old-state"
    dst = tmp_path / "new-state"
    src.mkdir()
    dst.mkdir()
    bogus = src / "dispatches" / "missing.md"
    bogus.parent.mkdir(parents=True)
    data = {
        "version": 1,
        "events": [
            {"kind": "review_checkout_removal_failed", "data": {"reviews_dir": str(bogus)}},
        ],
    }
    new_data, count, error = _walk_and_rewrite(data, src, dst)
    assert error is not None
    assert "does not exist" in error
    assert count == 0
    assert new_data == data


def test_rewrite_state_json_paths_missing_file_is_ok_zero(tmp_path: Path) -> None:
    state_path = tmp_path / "nonexistent-state.json"
    result = _rewrite_state_json_paths(state_path, tmp_path / "old", tmp_path / "new")
    assert result.ok is True
    assert result.rewritten == 0
    assert result.error is None


def test_rewrite_state_json_paths_returns_ok_false_on_state_lock_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_root = tmp_path / "old-state"
    dst_root = tmp_path / "new-state"
    src_root.mkdir()
    dst_root.mkdir()
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"version": 1}), encoding="utf-8")

    @contextmanager
    def raising_lock(path: Path) -> Any:
        raise StateLockBusy("lock held by another process")
        yield  # pragma: no cover -- makes this a generator like the real state_lock

    monkeypatch.setattr("charlie_work.state_migration.state_lock", raising_lock)

    result = _rewrite_state_json_paths(state_path, src_root, dst_root)

    assert result.ok is False
    assert result.rewritten == 0
    assert result.error is not None
    assert "could not acquire state lock" in result.error


def test_rewrite_state_json_paths_returns_ok_false_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_root = tmp_path / "old-state"
    dst_root = tmp_path / "new-state"
    src_root.mkdir()
    dst_root.mkdir()
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"version": 1}), encoding="utf-8")

    def raising_load(path: Path) -> dict[str, Any]:
        raise OSError("disk I/O error")

    monkeypatch.setattr("charlie_work.state_migration.load_state", raising_load)

    result = _rewrite_state_json_paths(state_path, src_root, dst_root)

    assert result.ok is False
    assert result.rewritten == 0
    assert result.error is not None
    assert "state rewrite I/O error" in result.error


def _make_state_with_embedded_paths(src_root: Path, *, pr_count: int = 1) -> dict[str, Any]:
    prs: dict[str, Any] = {}
    for i in range(1, pr_count + 1):
        pr_dir = src_root / "dispatches" / "reviews" / f"pr-{i}"
        pr_dir.mkdir(parents=True, exist_ok=True)
        prompt = pr_dir / "prompt.md"
        prompt.write_text("prompt")
        decision = pr_dir / "decision.md"
        decision.write_text("decision")
        cross_family = pr_dir / "cross-family-report.md"
        cross_family.write_text("report")
        prs[str(i)] = {
            "number": i,
            "title": f"PR {i} -- has {src_root} in title for non-hit test",
            "prompt_path": str(prompt),
            "decision_path": str(decision),
            "cross_family_report": str(cross_family),
            "verdict_source": str(decision),
        }
    return {
        "version": 1,
        "issues": {"101": {"number": 101, "title": "some issue"}},
        "prs": prs,
        "events": [],
    }


def test_apply_rewrites_embedded_paths_in_state_json(tmp_path: Path) -> None:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    src_root.mkdir()

    state_data = _make_state_with_embedded_paths(src_root, pr_count=2)
    state_file = src_root / "state.json"
    state_file.write_text(json.dumps(state_data), encoding="utf-8")

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=list(src_root.iterdir()),
        dst_names=[],
        registered_worktrees=[],
    )
    assert plan.blocked == ()

    outcome = apply_state_dir_migration(plan)

    assert outcome.ok is True
    assert outcome.rewritten_paths == 8
    assert outcome.error is None

    rewritten = json.loads((dst_root / "state.json").read_text(encoding="utf-8"))
    for pr_data in rewritten["prs"].values():
        for field in ("prompt_path", "decision_path", "cross_family_report", "verdict_source"):
            value = pr_data[field]
            assert str(dst_root) in value, f"{field} still names old root: {value}"
            assert str(src_root) not in value, f"{field} still names old root: {value}"
            assert Path(value).exists(), f"{field} rewritten path does not exist: {value}"

    for pr_data in rewritten["prs"].values():
        assert str(src_root) in pr_data["title"], "title should be unchanged"

    assert set(rewritten["prs"]) == set(state_data["prs"])
    assert set(rewritten["issues"]) == set(state_data["issues"])


def test_apply_no_state_json_reports_zero_rewrites(tmp_path: Path) -> None:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    src_root.mkdir()
    (src_root / "issues").mkdir()
    (src_root / "logs").mkdir()

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[src_root / "issues", src_root / "logs"],
        dst_names=[],
        registered_worktrees=[],
    )

    outcome = apply_state_dir_migration(plan)

    assert outcome.ok is True
    assert outcome.rewritten_paths == 0


def test_apply_state_json_with_no_embedded_paths_reports_zero(tmp_path: Path) -> None:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    src_root.mkdir()
    (src_root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[src_root / "state.json"],
        dst_names=[],
        registered_worktrees=[],
    )

    outcome = apply_state_dir_migration(plan)

    assert outcome.ok is True
    assert outcome.rewritten_paths == 0


def test_apply_rewrite_failure_returns_ok_false_with_moved(tmp_path: Path) -> None:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    src_root.mkdir()

    bogus_path = src_root / "dispatches" / "missing.md"
    state_data = {
        "version": 1,
        "issues": {},
        "prs": {"1": {"prompt_path": str(bogus_path)}},
        "events": [],
    }
    (src_root / "state.json").write_text(json.dumps(state_data), encoding="utf-8")

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[src_root / "state.json"],
        dst_names=[],
        registered_worktrees=[],
    )

    outcome = apply_state_dir_migration(plan)

    assert outcome.ok is False
    assert outcome.moved == ("state.json",)
    assert outcome.rewritten_paths == 0
    assert outcome.error is not None
    assert "path rewrite failed" in outcome.error
    assert "does not exist" in outcome.error


def test_apply_uses_injected_state_rewriter_seam(tmp_path: Path) -> None:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    src_root.mkdir()
    (src_root / "issues").mkdir()

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[src_root / "issues"],
        dst_names=[],
        registered_worktrees=[],
    )

    def fake_rewriter(state_path: Path, src: Path, dst: Path) -> StateRewriteResult:
        return StateRewriteResult(ok=True, rewritten=5)

    outcome = apply_state_dir_migration(plan, state_rewriter=fake_rewriter)

    assert outcome.ok is True
    assert outcome.rewritten_paths == 5


def test_apply_injected_state_rewriter_failure_propagates(tmp_path: Path) -> None:
    src_root = tmp_path / "src-state"
    dst_root = tmp_path / "dst-state"
    src_root.mkdir()
    (src_root / "issues").mkdir()

    plan = plan_state_dir_migration(
        repo_root=tmp_path,
        src_root=src_root,
        dst_root=dst_root,
        src_children=[src_root / "issues"],
        dst_names=[],
        registered_worktrees=[],
    )

    def failing_rewriter(state_path: Path, src: Path, dst: Path) -> StateRewriteResult:
        return StateRewriteResult(ok=False, error="lock timeout")

    outcome = apply_state_dir_migration(plan, state_rewriter=failing_rewriter)

    assert outcome.ok is False
    assert outcome.moved == ("issues",)
    assert outcome.rewritten_paths == 0
    assert "lock timeout" in (outcome.error or "")
