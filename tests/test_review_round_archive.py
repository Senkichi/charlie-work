from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import charlie_work.rework_prompts as rework_prompts
import charlie_work.workflow as workflow
from charlie_work.workflow import OrchestratorApp, _existing_round_numbers

from _review_fixtures import (
    _PR_NUMBER,
    _pr_dir,
    _record,
    _round_archive_app,
    _round_dir,
)


_ARCHIVE_FILES = ("review-decision.json", "rework-prompt.md", "rework-dispatch-note.txt")


def test_ac1_two_rounds_leave_distinct_archived_content_for_each_round(tmp_path: Path) -> None:
    app, paths = _round_archive_app(tmp_path)

    _record(app, head="sha-r1", summary="round one summary", required_changes=["round one change"])
    _record(app, head="sha-r2", summary="round two summary", required_changes=["round two change"])

    round1_dir = _round_dir(paths, 1)
    round2_dir = _round_dir(paths, 2)
    pr_dir = _pr_dir(paths)

    for name in _ARCHIVE_FILES:
        assert (round1_dir / name).is_file(), f"round-1/{name} missing"
        assert (round2_dir / name).is_file(), f"round-2/{name} missing"

    round1_decision = json.loads((round1_dir / "review-decision.json").read_text(encoding="utf-8"))
    round2_decision = json.loads((round2_dir / "review-decision.json").read_text(encoding="utf-8"))
    live_decision = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))

    assert round1_decision["summary"] == "round one summary"
    assert round1_decision["required_changes"] == ["round one change"]
    assert round2_decision["summary"] == "round two summary"
    assert round2_decision["required_changes"] == ["round two change"]
    assert live_decision["summary"] == "round two summary"

    assert round1_decision != round2_decision
    assert round1_decision != live_decision
    assert round2_decision == live_decision

    round1_prompt = (round1_dir / "rework-prompt.md").read_text(encoding="utf-8")
    round2_prompt = (round2_dir / "rework-prompt.md").read_text(encoding="utf-8")
    live_prompt = (pr_dir / "rework-prompt.md").read_text(encoding="utf-8")
    assert round1_prompt != round2_prompt
    assert round1_prompt != live_prompt
    assert round2_prompt == live_prompt

    round1_note = (round1_dir / "rework-dispatch-note.txt").read_text(encoding="utf-8")
    round2_note = (round2_dir / "rework-dispatch-note.txt").read_text(encoding="utf-8")
    live_note = (pr_dir / "rework-dispatch-note.txt").read_text(encoding="utf-8")
    assert round1_note != round2_note
    assert round1_note != live_note
    assert round2_note == live_note


def test_archived_round_carries_diff_patch(tmp_path: Path) -> None:
    app, paths = _round_archive_app(tmp_path)
    pr_dir = _pr_dir(paths)
    pr_dir.mkdir(parents=True, exist_ok=True)

    (pr_dir / "diff.patch").write_text("ROUND-ONE DIFF", encoding="utf-8")
    _record(app, head="sha-r1", summary="round one summary", required_changes=["change one"])
    (pr_dir / "diff.patch").write_text("ROUND-TWO DIFF", encoding="utf-8")
    _record(app, head="sha-r2", summary="round two summary", required_changes=["change two"])

    assert (_round_dir(paths, 1) / "diff.patch").read_text(encoding="utf-8") == "ROUND-ONE DIFF"
    assert (_round_dir(paths, 2) / "diff.patch").read_text(encoding="utf-8") == "ROUND-TWO DIFF"
    assert (pr_dir / "diff.patch").read_text(encoding="utf-8") == "ROUND-TWO DIFF"


def test_archived_round_carries_diff_patch_for_approved_verdict(tmp_path: Path) -> None:
    app, paths = _round_archive_app(tmp_path)
    pr_dir = _pr_dir(paths)
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "diff.patch").write_text("APPROVED-ROUND DIFF", encoding="utf-8")

    app.gh.pr_head_shas[_PR_NUMBER] = "sha-approved"
    result = app.record_review(
        _PR_NUMBER,
        "approved",
        summary="looks good",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True

    assert (_round_dir(paths, 1) / "diff.patch").read_text(
        encoding="utf-8"
    ) == "APPROVED-ROUND DIFF"
    assert (_round_dir(paths, 1) / "review-decision.json").is_file()


def test_archived_round_without_diff_patch_is_unchanged(tmp_path: Path) -> None:
    app, paths = _round_archive_app(tmp_path)
    _record(app, head="sha-legacy", summary="legacy summary", required_changes=["legacy change"])

    assert not (_round_dir(paths, 1) / "diff.patch").exists()
    assert (_round_dir(paths, 1) / "review-decision.json").is_file()


def _assert_retry_reuses_round(app: OrchestratorApp, paths: Any) -> None:
    rounds_dir = _pr_dir(paths) / "rounds"
    _record(app, head="sha-retry", summary="retry summary", required_changes=["retry change"])
    assert _existing_round_numbers(rounds_dir) == [1]

    _record(app, head="sha-retry", summary="retry summary", required_changes=["retry change"])
    assert _existing_round_numbers(rounds_dir) == [1], (
        "a byte-identical same-head retry must reuse round-1, not mint round-2"
    )


def _assert_distinct_same_head_mints_round_and_preserves_prior(
    app: OrchestratorApp, paths: Any
) -> None:
    rounds_dir = _pr_dir(paths) / "rounds"
    _record(app, head="sha-distinct", summary="first summary", required_changes=["first change"])
    round1_dir = _round_dir(paths, 1)
    before = {name: (round1_dir / name).read_bytes() for name in _ARCHIVE_FILES}

    _record(
        app,
        head="sha-distinct",
        summary="second summary -- different from the first",
        required_changes=["second change -- different from the first"],
    )
    for name in _ARCHIVE_FILES:
        assert (round1_dir / name).read_bytes() == before[name], (
            f"round-1's archived {name} must survive a distinct same-head verdict untouched"
        )
    assert _existing_round_numbers(rounds_dir) == [1, 2], (
        "a distinct verdict on an unchanged head must mint round-2"
    )


def _assert_advanced_head_mints_round(app: OrchestratorApp, paths: Any) -> None:
    rounds_dir = _pr_dir(paths) / "rounds"
    _record(app, head="sha-adv-1", summary="first summary", required_changes=["first change"])
    _record(app, head="sha-adv-2", summary="second summary", required_changes=["second change"])
    assert _existing_round_numbers(rounds_dir) == [1, 2]


def test_ac2_case_a_retry_reuses_same_round(tmp_path: Path) -> None:
    app, paths = _round_archive_app(tmp_path)
    _assert_retry_reuses_round(app, paths)


def test_ac2_case_b_distinct_same_head_mints_new_round_and_preserves_prior(
    tmp_path: Path,
) -> None:
    app, paths = _round_archive_app(tmp_path)
    _assert_distinct_same_head_mints_round_and_preserves_prior(app, paths)


def test_ac2_case_c_advanced_head_mints_new_round(tmp_path: Path) -> None:
    app, paths = _round_archive_app(tmp_path)
    _assert_advanced_head_mints_round(app, paths)


def test_ac8_mutation_i_always_next_breaks_retry_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _always_mint_next(rounds_dir: Path, decision_payload: Any) -> int:
        highest = max(_existing_round_numbers(rounds_dir), default=0)
        return highest + 1

    monkeypatch.setattr(workflow, "_next_round_number", _always_mint_next)

    app, paths = _round_archive_app(tmp_path)
    with pytest.raises(AssertionError, match="must reuse round-1"):
        _assert_retry_reuses_round(app, paths)


class _HeadOnlyCompareMutationDrive(NamedTuple):
    captured: AssertionError | None


@pytest.fixture
def _driven_head_only_compare_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _HeadOnlyCompareMutationDrive:
    monkeypatch.setattr(rework_prompts, "_ROUND_COMPARE_KEYS", ("reviewed_head_sha",))

    app, paths = _round_archive_app(tmp_path)
    captured: AssertionError | None = None
    try:
        _assert_distinct_same_head_mints_round_and_preserves_prior(app, paths)
    except AssertionError as exc:
        captured = exc
    return _HeadOnlyCompareMutationDrive(captured=captured)


def test_ac8_mutation_ii_head_only_compare_breaks_distinct_verdict_isolation(
    _driven_head_only_compare_mutation: _HeadOnlyCompareMutationDrive,
) -> None:
    captured = _driven_head_only_compare_mutation.captured
    assert captured is not None, (
        "under the narrowed compare keys the AC2(b) helper must fail "
        "-- a distinct verdict on an unchanged head must overwrite round-1's "
        "archived content (the data-loss bug W11 exists to fix); any change "
        "decoupling `_next_round_number` from `rework_prompts._ROUND_COMPARE_KEYS` "
        f"defeats this pin: {captured}"
    )
    assert "must survive a distinct" in str(captured), str(captured)


_AC6_TARGET_FILENAMES = ("review-decision.json", "rework-prompt.md", "rework-dispatch-note.txt")
_AC6_APPROVED_WRITERS = {"_write_json", "_write_text_atomic"}
_AC6_RAW_WRITE_ATTRS = {"write_text", "write_bytes"}
_AC6_FILENAMES_WITHOUT_LOCAL_APPROVED_WRITER = frozenset({"review-decision.json"})


def _ac6_call_func_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def test_ac6_module_wide_write_sites_for_archived_filenames_are_atomic() -> None:
    sources = [inspect.getsource(workflow), inspect.getsource(rework_prompts)]
    trees = [ast.parse(source) for source in sources]

    function_nodes = [
        node
        for tree in trees
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]

    violations: list[str] = []
    approved_targets: set[str] = set()

    for func in function_nodes:
        if func.name in _AC6_APPROVED_WRITERS:
            continue

        assigned_rhs: dict[str, list[str]] = {}
        for node in ast.walk(func):
            if isinstance(node, ast.Assign):
                rhs_text = ast.unparse(node.value)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigned_rhs.setdefault(target.id, []).append(rhs_text)

        def _resolve(expr: ast.expr, _assigned=assigned_rhs) -> list[str]:
            if isinstance(expr, ast.Name):
                return _assigned.get(expr.id, [ast.unparse(expr)])
            return [ast.unparse(expr)]

        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            called_name = _ac6_call_func_name(node)

            if called_name in _AC6_APPROVED_WRITERS and node.args:
                approved_targets.update(_resolve(node.args[0]))
                continue

            if not (
                isinstance(node.func, ast.Attribute) and node.func.attr in _AC6_RAW_WRITE_ATTRS
            ):
                continue

            candidate_texts = _resolve(node.func.value)
            for filename in _AC6_TARGET_FILENAMES:
                if any(filename in text for text in candidate_texts):
                    violations.append(
                        f"{func.name}:{node.lineno} raw .{node.func.attr}(...) targets "
                        f"{filename!r} outside _write_json/_write_text_atomic"
                    )

    assert violations == [], violations

    for filename in _AC6_TARGET_FILENAMES:
        if filename in _AC6_FILENAMES_WITHOUT_LOCAL_APPROVED_WRITER:
            continue
        assert any(filename in text for text in approved_targets), (
            f"expected at least one _write_json/_write_text_atomic call "
            f"targeting {filename!r}; none found -- the violations check "
            f"above may be vacuously passing"
        )
