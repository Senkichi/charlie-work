from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import yaml

from _collect_gate_helpers import _apply_cli_mocks, _CI_YML, _make_cli_args
from charlie_work.collect_only_gate import (
    CollectOnlyFinding,
    CollectOnlyResult,
    collect_leaf_names,
    compare_collect_only,
    extract_leaf_name,
    parse_collect_only_output,
    render_gate_report,
)
from charlie_work.collect_only_gate_command import (
    run_collect_only_check_command,
)
from _src_ast import parsed


def test_parse_collect_only_output_basic() -> None:
    output = (
        "tests/test_foo.py::test_a\n"
        "tests/test_foo.py::TestClass::test_b\n"
        "tests/test_bar.py::test_c[1]\n"
        "3 tests collected\n"
    )
    ids = parse_collect_only_output(output)
    assert ids == [
        "tests/test_foo.py::test_a",
        "tests/test_foo.py::TestClass::test_b",
        "tests/test_bar.py::test_c[1]",
    ]


def test_parse_collect_only_output_skips_blank_and_summary() -> None:
    output = "\ntests/test_foo.py::test_a\n\nno tests collected in 0.01s\n"
    ids = parse_collect_only_output(output)
    assert ids == ["tests/test_foo.py::test_a"]


def test_parse_collect_only_output_strips_carriage_returns() -> None:
    output = "tests/test_foo.py::test_a\r\n"
    ids = parse_collect_only_output(output)
    assert ids == ["tests/test_foo.py::test_a"]


def test_parse_collect_only_output_normalizes_backslashes() -> None:
    output = "tests\\test_foo.py::test_a\n"
    ids = parse_collect_only_output(output)
    assert ids == ["tests/test_foo.py::test_a"]


def test_parse_collect_only_output_empty() -> None:
    assert parse_collect_only_output("") == []
    assert parse_collect_only_output("no tests collected\n") == []


def test_extract_leaf_name_function() -> None:
    assert extract_leaf_name("tests/test_foo.py::test_a") == (
        "tests/test_foo.py",
        "test_a",
    )


def test_extract_leaf_name_class_method() -> None:
    assert extract_leaf_name("tests/test_foo.py::TestClass::test_b") == (
        "tests/test_foo.py",
        "TestClass::test_b",
    )


def test_extract_leaf_name_parametrized() -> None:
    assert extract_leaf_name("tests/test_foo.py::test_c[1]") == (
        "tests/test_foo.py",
        "test_c[1]",
    )


def test_extract_leaf_name_nested_class() -> None:
    assert extract_leaf_name("tests/test_foo.py::Outer::Inner::test_d") == (
        "tests/test_foo.py",
        "Outer::Inner::test_d",
    )


def test_extract_leaf_name_no_double_colon() -> None:
    assert extract_leaf_name("no tests collected") is None


def test_collect_leaf_names_basic() -> None:
    output = (
        "tests/test_foo.py::test_a\n"
        "tests/test_foo.py::TestClass::test_b\n"
        "tests/test_bar.py::test_a\n"
    )
    leaf_counts, module_leaves = collect_leaf_names(output)
    assert leaf_counts == Counter({"test_a": 2, "TestClass::test_b": 1})
    assert module_leaves["tests/test_foo.py"] == Counter({"test_a": 1, "TestClass::test_b": 1})
    assert module_leaves["tests/test_bar.py"] == Counter({"test_a": 1})


def test_collect_leaf_names_parametrize_counts() -> None:
    output = "tests/test_foo.py::test_c[1]\ntests/test_foo.py::test_c[2]\n"
    leaf_counts, _ = collect_leaf_names(output)
    assert leaf_counts == Counter({"test_c[1]": 1, "test_c[2]": 1})


def test_verbatim_relocation_passes() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo_split.py::test_a\ntests/test_foo_split.py::test_b\n"
    result = compare_collect_only(base, head)
    assert result.ok is True
    assert result.findings == ()


def test_no_change_passes() -> None:
    output = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    result = compare_collect_only(output, output)
    assert result.ok is True


def test_renamed_leaf_fails() -> None:
    base = "tests/test_foo.py::test_a\n"
    head = "tests/test_foo.py::test_a_renamed\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    kinds = {f.kind for f in result.findings}
    assert "removed" in kinds
    assert "added" in kinds


def test_added_leaf_is_reported() -> None:
    base = "tests/test_foo.py::test_a\n"
    head = "tests/test_foo.py::test_a\ntests/test_foo.py::test_new\n"
    result = compare_collect_only(base, head)
    added = [f for f in result.findings if f.kind == "added"]
    assert len(added) == 1
    assert added[0].leaf_name == "test_new"
    assert added[0].base_count == 0
    assert added[0].head_count == 1


def test_removed_leaf_fails() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo.py::test_a\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    assert any(f.kind == "removed" and f.leaf_name == "test_b" for f in result.findings)


def test_dropped_parametrize_case_fails() -> None:
    base = "tests/test_foo.py::test_c[1]\ntests/test_foo.py::test_c[2]\n"
    head = "tests/test_foo.py::test_c[1]\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    assert any(f.kind == "removed" and f.leaf_name == "test_c[2]" for f in result.findings)


def test_sibling_reappearance_passes() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo.py::test_a\ntests/test_bar.py::test_b\n"
    result = compare_collect_only(base, head)
    assert result.ok is True


def test_missing_sibling_reappearance_fails() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo.py::test_a\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    missing = [f for f in result.findings if f.kind == "missing_sibling"]
    assert len(missing) == 1
    assert missing[0].leaf_name == "test_b"
    assert missing[0].source_module == "tests/test_foo.py"


def test_class_wrapping_dodge_fails() -> None:
    base = "tests/test_a.py::test_foo\n"
    head = "tests/test_a.py::TestClass::test_foo\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    kinds = {f.kind for f in result.findings}
    assert "removed" in kinds
    assert "added" in kinds
    missing = [f for f in result.findings if f.kind == "missing_sibling"]
    assert len(missing) == 1
    assert missing[0].leaf_name == "test_foo"


def test_move_outside_tests_fails_sibling_check() -> None:
    base = "tests/test_foo.py::test_a\n"
    head = "src/test_foo.py::test_a\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    missing = [f for f in result.findings if f.kind == "missing_sibling"]
    assert len(missing) == 1
    assert missing[0].leaf_name == "test_a"
    assert missing[0].source_module == "tests/test_foo.py"


def test_multiple_leaves_one_missing_sibling() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\ntests/test_foo.py::test_c\n"
    head = "tests/test_bar.py::test_a\ntests/test_baz.py::test_b\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    missing = [f for f in result.findings if f.kind == "missing_sibling"]
    assert len(missing) == 1
    assert missing[0].leaf_name == "test_c"


def test_scope_removed_row_fails() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo.py::test_a\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    removed = [f for f in result.findings if f.kind == "removed"]
    assert len(removed) == 1
    assert removed[0].leaf_name == "test_b"
    assert removed[0].fails_gate is True
    assert result.failures == tuple(f for f in result.findings if f.fails_gate)


def test_scope_missing_sibling_row_fails() -> None:
    base = "tests/test_foo.py::test_a\n"
    head = "src/test_foo.py::test_a\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    missing = [f for f in result.findings if f.kind == "missing_sibling"]
    assert len(missing) == 1
    assert missing[0].fails_gate is True


def test_scope_count_mismatch_shrunk_row_fails() -> None:
    base = "tests/test_foo.py::test_init\ntests/test_bar.py::test_init\n"
    head = "tests/test_foo.py::test_init\n"
    result = compare_collect_only(base, head)
    assert result.ok is False
    mismatches = [f for f in result.findings if f.kind == "count_mismatch"]
    assert len(mismatches) == 1
    assert mismatches[0].leaf_name == "test_init"
    assert mismatches[0].base_count == 2
    assert mismatches[0].head_count == 1
    assert mismatches[0].fails_gate is True


def test_scope_added_row_passes() -> None:
    base = "tests/test_foo.py::test_a\n"
    head = "tests/test_foo.py::test_a\ntests/test_foo.py::test_new\n"
    result = compare_collect_only(base, head)
    assert result.ok is True
    assert result.failures == ()
    added = [f for f in result.findings if f.kind == "added"]
    assert len(added) == 1
    assert added[0].leaf_name == "test_new"
    assert added[0].fails_gate is False


def test_scope_count_mismatch_grown_row_passes() -> None:
    base = "tests/test_foo.py::test_init\n"
    head = "tests/test_foo.py::test_init\ntests/test_bar.py::test_init\n"
    result = compare_collect_only(base, head)
    assert result.ok is True
    assert result.failures == ()
    mismatches = [f for f in result.findings if f.kind == "count_mismatch"]
    assert len(mismatches) == 1
    assert mismatches[0].leaf_name == "test_init"
    assert mismatches[0].base_count == 1
    assert mismatches[0].head_count == 2
    assert mismatches[0].fails_gate is False


def test_pure_addition_pr_passes() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = (
        "tests/test_foo.py::test_a\n"
        "tests/test_foo.py::test_b\n"
        "tests/test_new_module.py::test_x\n"
        "tests/test_new_module.py::test_y[param]\n"
        "tests/test_new_module.py::TestNew::test_z\n"
    )
    result = compare_collect_only(base, head)
    assert result.ok is True
    assert result.failures == ()
    kinds = {f.kind for f in result.findings}
    assert kinds == {"added"}
    assert len(result.findings) == 3


def test_relocation_plus_new_test_passes() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo.py::test_a\ntests/test_bar.py::test_b\ntests/test_bar.py::test_new\n"
    result = compare_collect_only(base, head)
    assert result.ok is True
    added = [f for f in result.findings if f.kind == "added"]
    assert [f.leaf_name for f in added] == ["test_new"]


def test_scoping_mutation_control_drop_one_add_one_fails() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo.py::test_a\ntests/test_foo.py::test_x\n"
    result = compare_collect_only(base, head)

    assert sum(result.base_leaf_counts.values()) == sum(result.head_leaf_counts.values())

    assert result.ok is False
    kinds = {f.kind for f in result.findings}
    assert "removed" in kinds
    assert "added" in kinds
    assert any(f.kind == "removed" and f.leaf_name == "test_b" for f in result.failures)


def test_fails_gate_unknown_kind_fails_closed() -> None:
    finding = CollectOnlyFinding(kind="surprise_new_kind", leaf_name="test_a")
    assert finding.fails_gate is True


def test_fails_gate_count_mismatch_missing_counts_fails_closed() -> None:
    finding = CollectOnlyFinding(kind="count_mismatch", leaf_name="test_a")
    assert finding.fails_gate is True


def test_mutation_full_node_id_equality_rejects_verbatim_relocation() -> None:
    base = "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n"
    head = "tests/test_foo_split.py::test_a\ntests/test_foo_split.py::test_b\n"

    result = compare_collect_only(base, head)
    assert result.ok is True, (
        "Leaf-name multiset equality must pass a verbatim relocation. "
        "If this fails, the gate has regressed to the full-node-ID defect (graft K)."
    )

    base_ids = set(parse_collect_only_output(base))
    head_ids = set(parse_collect_only_output(head))
    full_node_id_equal = base_ids == head_ids
    assert full_node_id_equal is False, (
        "Full-node-ID set equality must reject a verbatim relocation "
        "(the module path changed). This is graft K's defect -- the test "
        "proves the leaf-name multiset fix is load-bearing."
    )


def test_no_hardcoded_test_name_list_in_gate_source() -> None:
    import charlie_work.collect_only_gate as gate_mod

    tree = parsed(Path(gate_mod.__file__))

    suspicious: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            elements = node.elts
            if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in elements):
                values = [e.value for e in elements]
                joined = " ".join(values)
                if len(values) >= 2 and "test" in joined.lower():
                    suspicious.append(str(values))

    assert not suspicious, (
        f"Gate source contains suspicious string-literal lists that look like "
        f"hardcoded test names: {suspicious}. The moved-test set must be "
        f"diff-derived (graft E, rule #9), never hand-typed."
    )


def test_render_gate_report_pass() -> None:
    result = CollectOnlyResult(
        base_leaf_counts=Counter({"test_a": 1}),
        head_leaf_counts=Counter({"test_a": 1}),
    )
    report = render_gate_report(result)
    assert "PASSED" in report
    assert "1" in report


def test_render_gate_report_fail() -> None:
    result = CollectOnlyResult(
        base_leaf_counts=Counter({"test_a": 1, "test_b": 1}),
        head_leaf_counts=Counter({"test_a": 1}),
        findings=(
            CollectOnlyFinding(
                kind="missing_sibling",
                leaf_name="test_b",
                source_module="tests/test_foo.py",
                detail="leaf removed from tests/test_foo.py",
            ),
        ),
    )
    report = render_gate_report(result)
    assert "FAILED" not in report
    assert "missing_sibling" in report
    assert "test_b" in report
    assert "tests/test_foo.py" in report
    assert "enforcement" in report.lower()


def test_cli_collect_only_check_passes_verbatim_relocation(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "base_collect.txt").write_text(
        "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n", encoding="utf-8"
    )
    (tmp_path / "head_collect.txt").write_text(
        "tests/test_foo_split.py::test_a\ntests/test_foo_split.py::test_b\n",
        encoding="utf-8",
    )
    result = run_collect_only_check_command(_make_cli_args(tmp_path))
    assert result.ok is True
    assert result.data["base_leaf_count"] == 2
    assert result.data["head_leaf_count"] == 2
    assert result.data["findings"] == []


def test_cli_collect_only_check_fails_on_missing_leaf(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "base_collect.txt").write_text(
        "tests/test_foo.py::test_a\ntests/test_foo.py::test_b\n", encoding="utf-8"
    )
    (tmp_path / "head_collect.txt").write_text("tests/test_foo.py::test_a\n", encoding="utf-8")
    result = run_collect_only_check_command(_make_cli_args(tmp_path))
    assert result.ok is False
    assert len(result.data["findings"]) > 0
    kinds = {f["kind"] for f in result.data["findings"]}
    assert "removed" in kinds


def test_cli_collect_only_check_passes_pure_addition(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "base_collect.txt").write_text("tests/test_foo.py::test_a\n", encoding="utf-8")
    (tmp_path / "head_collect.txt").write_text(
        "tests/test_foo.py::test_a\ntests/test_new_module.py::test_b\n", encoding="utf-8"
    )
    result = run_collect_only_check_command(_make_cli_args(tmp_path))
    assert result.ok is True
    assert result.data["failing_count"] == 0
    assert len(result.data["findings"]) == 1
    finding = result.data["findings"][0]
    assert finding["kind"] == "added"
    assert finding["leaf_name"] == "test_b"
    assert finding["fails"] is False


def test_cli_collect_only_check_fails_on_missing_collect_file(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    result = run_collect_only_check_command(_make_cli_args(tmp_path))
    assert result.ok is False
    assert "not found" in result.message or "collect file" in result.message.lower()


def test_cli_collect_only_check_writes_output_file(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "base_collect.txt").write_text("tests/test_foo.py::test_a\n", encoding="utf-8")
    (tmp_path / "head_collect.txt").write_text("tests/test_foo.py::test_a\n", encoding="utf-8")
    args = _make_cli_args(tmp_path, output="gate_report.txt")
    result = run_collect_only_check_command(args)
    assert result.ok is True
    report = (tmp_path / "gate_report.txt").read_text(encoding="utf-8")
    assert "PASSED" in report


def test_collect_only_gate_job_steps_use_bash_shell() -> None:
    assert _CI_YML.exists(), f"ci.yml not found at {_CI_YML}"
    workflow = yaml.safe_load(_CI_YML.read_text(encoding="utf-8"))

    job = workflow["jobs"]["collect-only-gate"]
    by_name = {s["name"]: s for s in job["steps"] if "name" in s}

    head_step = by_name["Collect tests at head"]
    assert head_step.get("shell") == "bash", (
        "ci.yml 'Collect tests at head' step must set shell: bash -- the "
        "|| true idiom is bash, not pwsh (true is not a pwsh command)"
    )

    base_step = by_name["Collect tests at base"]
    assert base_step.get("shell") == "bash", (
        "ci.yml 'Collect tests at base' step must set shell: bash -- the "
        "run block is a bash script (set -e, trap, subshell) that pwsh "
        "cannot parse"
    )

    gate_step = by_name["Run collect-only gate"]
    assert gate_step.get("shell") == "bash", (
        "ci.yml 'Run collect-only gate' step must set shell: bash -- the "
        "multi-line run block uses bash \\ line continuations that pwsh "
        "cannot parse (ParserError: Missing expression after unary '--')"
    )
