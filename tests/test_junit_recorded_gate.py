from __future__ import annotations

import argparse
import ast
from pathlib import Path

import yaml

from charlie_work.junit_recorded_gate import (
    compare_recorded_vs_collected,
    compare_recorded_vs_collected_multi,
    junit_testcase_keys,
    count_collected_tests,
    count_junit_testcases,
    render_gate_report,
)
from charlie_work.junit_recorded_gate_command import (
    run_junit_recorded_check_command,
)


def test_count_junit_single_suite() -> None:
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="3" time="0.1">'
        '<testcase classname="t" name="a" time="0.01" />'
        '<testcase classname="t" name="b" time="0.01" />'
        '<testcase classname="t" name="c" time="0.01" />'
        "</testsuite></testsuites>"
    )
    result = count_junit_testcases(xml)
    assert result.testcase_count == 3
    assert result.suite_tests_attr == 3
    assert result.internal_consistency_ok is True


def test_count_junit_multi_suite_xdist() -> None:
    xml = (
        "<testsuites>"
        '<testsuite name="pytest" tests="2" errors="0" failures="0" skipped="0">'
        '<testcase classname="t" name="a" time="0" />'
        '<testcase classname="t" name="b" time="0" />'
        "</testsuite>"
        '<testsuite name="pytest" tests="2" errors="0" failures="0" skipped="0">'
        '<testcase classname="t" name="c" time="0" />'
        '<testcase classname="t" name="d" time="0" />'
        "</testsuite>"
        "</testsuites>"
    )
    result = count_junit_testcases(xml)
    assert result.testcase_count == 4
    assert result.suite_tests_attr == 4
    assert result.internal_consistency_ok is True


def test_count_junit_internal_inconsistency_detected() -> None:
    xml = (
        '<testsuites><testsuite name="pytest" tests="5" errors="0" failures="0" skipped="0">'
        '<testcase classname="t" name="a" time="0" />'
        '<testcase classname="t" name="b" time="0" />'
        '<testcase classname="t" name="c" time="0" />'
        "</testsuite></testsuites>"
    )
    result = count_junit_testcases(xml)
    assert result.testcase_count == 3
    assert result.suite_tests_attr == 5
    assert result.internal_consistency_ok is False


def test_count_junit_missing_tests_attr_falls_back_to_element_count() -> None:
    xml = (
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="t" name="a" time="0" />'
        '<testcase classname="t" name="b" time="0" />'
        "</testsuite></testsuites>"
    )
    result = count_junit_testcases(xml)
    assert result.testcase_count == 2
    assert result.suite_tests_attr == 2
    assert result.internal_consistency_ok is True


def test_count_junit_malformed_xml_returns_zero() -> None:
    result = count_junit_testcases("<not><closed>")
    assert result.testcase_count == 0
    assert result.suite_tests_attr == 0
    assert result.internal_consistency_ok is False


def test_count_collected_summary_line() -> None:
    output = (
        "tests/test_foo.py::test_a\n"
        "tests/test_foo.py::test_b\n"
        "tests/test_foo.py::test_c\n"
        "3 tests collected in 0.05s\n"
    )
    assert count_collected_tests(output) == 3


def test_count_collected_q_file_count_format() -> None:
    output = "tests/test_foo.py: 10\ntests/test_bar.py: 5\ntests/test_baz.py: 241\n"
    assert count_collected_tests(output) == 256


def test_count_collected_q_format_matches_real_repo_total() -> None:
    output = (
        "tests/test_worktree.py: 241\ntests/test_charlie_work.py: 11\ntests/test_janitor.py: 1\n"
    )
    assert count_collected_tests(output) == 253


def test_count_collected_node_id_format_no_summary() -> None:
    output = (
        "tests/test_foo.py::test_a\n"
        "tests/test_foo.py::TestClass::test_b\n"
        "tests/test_bar.py::test_c[1]\n"
    )
    assert count_collected_tests(output) == 3


def test_count_collected_empty_output_returns_zero() -> None:
    assert count_collected_tests("") == 0
    assert count_collected_tests("no tests collected\n") == 0
    assert count_collected_tests("some random stderr noise\n") == 0


def test_count_collected_summary_line_wins_over_file_counts() -> None:
    output = "tests/test_foo.py: 10\ntests/test_bar.py: 5\n7 tests collected in 0.1s\n"
    assert count_collected_tests(output) == 7


_JUNIT_3 = (
    '<testsuites><testsuite name="pytest" tests="3" errors="0" failures="0" skipped="0">'
    '<testcase classname="t" name="a" time="0" />'
    '<testcase classname="t" name="b" time="0" />'
    '<testcase classname="t" name="c" time="0" />'
    "</testsuite></testsuites>"
)
_COLLECT_3 = "tests/test_foo.py: 3\n"


def test_compare_passes_when_recorded_equals_collected() -> None:
    result = compare_recorded_vs_collected(_JUNIT_3, _COLLECT_3)
    assert result.ok is True
    assert result.recorded == 3
    assert result.collected == 3
    assert result.findings == ()


def test_compare_fails_on_truncated_tail() -> None:
    collect = "tests/test_big.py: 6245\n"
    junit = (
        '<testsuites><testsuite name="pytest" tests="5269" errors="0" '
        'failures="0" skipped="0">'
        + "".join(f'<testcase classname="t" name="t{i}" time="0" />' for i in range(5269))
        + "</testsuite></testsuites>"
    )
    result = compare_recorded_vs_collected(junit, collect)
    assert result.ok is False
    assert result.recorded == 5269
    assert result.collected == 6245
    kinds = {f.kind for f in result.findings}
    assert "recorded_vs_collected" in kinds
    assert "missing from junit" in next(
        f.detail for f in result.findings if f.kind == "recorded_vs_collected"
    )


def test_compare_fails_on_internal_junit_inconsistency() -> None:
    junit = (
        '<testsuites><testsuite name="pytest" tests="5" errors="0" failures="0" skipped="0">'
        '<testcase classname="t" name="a" time="0" />'
        '<testcase classname="t" name="b" time="0" />'
        '<testcase classname="t" name="c" time="0" />'
        "</testsuite></testsuites>"
    )
    result = compare_recorded_vs_collected(junit, _COLLECT_3)
    assert result.ok is False
    kinds = {f.kind for f in result.findings}
    assert "junit_internal" in kinds


def test_compare_fails_on_empty_junit() -> None:
    result = compare_recorded_vs_collected("<not><closed>", _COLLECT_3)
    assert result.ok is False
    kinds = {f.kind for f in result.findings}
    assert "empty_junit" in kinds
    assert "recorded_vs_collected" in kinds


def test_compare_fails_on_empty_collect() -> None:
    result = compare_recorded_vs_collected(_JUNIT_3, "")
    assert result.ok is False
    kinds = {f.kind for f in result.findings}
    assert "empty_collect" in kinds
    assert "recorded_vs_collected" in kinds


def test_compare_extra_in_junit_fails() -> None:
    collect = "tests/test_foo.py: 2\n"
    junit = (
        '<testsuites><testsuite name="pytest" tests="3" errors="0" failures="0" skipped="0">'
        '<testcase classname="t" name="a" time="0" />'
        '<testcase classname="t" name="b" time="0" />'
        '<testcase classname="t" name="c" time="0" />'
        "</testsuite></testsuites>"
    )
    result = compare_recorded_vs_collected(junit, collect)
    assert result.ok is False
    assert "extra in junit" in next(
        f.detail for f in result.findings if f.kind == "recorded_vs_collected"
    )


def test_render_report_pass() -> None:
    result = compare_recorded_vs_collected(_JUNIT_3, _COLLECT_3)
    report = render_gate_report(result)
    assert "PASSED" in report
    assert "3" in report


def test_render_report_fail_lists_findings() -> None:
    result = compare_recorded_vs_collected(_JUNIT_3, "tests/test_foo.py: 10\n")
    report = render_gate_report(result)
    assert "FAILED" not in report
    assert "recorded_vs_collected" in report
    assert "Recorded" in report
    assert "Collected" in report


def _junit(*names: str, classname: str = "t") -> str:
    cases = "".join(f'<testcase classname="{classname}" name="{n}" time="0" />' for n in names)
    return (
        f'<testsuites><testsuite name="pytest" tests="{len(names)}" errors="0" '
        f'failures="0" skipped="0">{cases}</testsuite></testsuites>'
    )


def test_junit_testcase_keys_lists_classname_name_pairs() -> None:
    assert junit_testcase_keys(_JUNIT_3) == (("t", "a"), ("t", "b"), ("t", "c"))
    assert junit_testcase_keys("<not xml") == ()


def test_multi_single_file_matches_single_file_function() -> None:
    assert compare_recorded_vs_collected_multi([_JUNIT_3], _COLLECT_3) == (
        compare_recorded_vs_collected(_JUNIT_3, _COLLECT_3)
    )


def test_multi_sums_counts_across_shards() -> None:
    result = compare_recorded_vs_collected_multi([_junit("a", "b"), _junit("c")], _COLLECT_3)
    assert result.ok is True
    assert result.recorded == 3
    assert result.suite_tests_attr == 3


def test_multi_flags_duplicate_even_when_counts_balance() -> None:
    result = compare_recorded_vs_collected_multi([_junit("a", "b"), _junit("b")], _COLLECT_3)
    assert result.ok is False
    kinds = [f.kind for f in result.findings]
    assert kinds == ["duplicate_testcase"]
    assert "t::b" in result.findings[0].detail


def test_multi_reports_shortfall_when_a_shard_is_missing() -> None:
    result = compare_recorded_vs_collected_multi([_junit("a", "b")], _COLLECT_3)
    assert [f.kind for f in result.findings] == ["recorded_vs_collected"]


def test_multi_internal_inconsistency_in_one_shard_fails() -> None:
    bad = _junit("c").replace('tests="1"', 'tests="2"')
    result = compare_recorded_vs_collected_multi([_junit("a", "b"), bad], _COLLECT_3)
    assert "junit_internal" in {f.kind for f in result.findings}


def test_multi_with_no_files_is_empty_junit() -> None:
    result = compare_recorded_vs_collected_multi([], _COLLECT_3)
    assert "empty_junit" in {f.kind for f in result.findings}


def _make_cli_args(
    tmp_path: Path,
    *,
    junit: str = "pytest-junit.xml",
    collect: str = "collected.txt",
    output: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        command="junit-recorded-check",
        junit=junit,
        collect=collect,
        output=output,
        repo=None,
        config=None,
        fleet_dir=None,
        dry_run=True,
    )


def _apply_cli_mocks(monkeypatch, tmp_path: Path) -> None:
    from charlie_work import cli as cli_module

    def mock_bootstrap(args):
        from charlie_work.config import OrchestratorConfig
        from charlie_work.github import GitHub
        from charlie_work.paths import RuntimePaths

        return cli_module.CommandContext(
            repo_root=tmp_path,
            config=OrchestratorConfig(),
            paths=RuntimePaths.__new__(RuntimePaths),
            gh=GitHub(repo_root=tmp_path, runtime=None, dry_run=True),
        )

    monkeypatch.setattr(cli_module, "bootstrap_command", mock_bootstrap)


def test_cli_passes_when_recorded_equals_collected(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "pytest-junit.xml").write_text(_JUNIT_3, encoding="utf-8")
    (tmp_path / "collected.txt").write_text(_COLLECT_3, encoding="utf-8")
    result = run_junit_recorded_check_command(_make_cli_args(tmp_path))
    assert result.ok is True
    assert result.data["recorded"] == 3
    assert result.data["collected"] == 3
    assert result.data["findings"] == []


def test_cli_fails_on_truncation(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "pytest-junit.xml").write_text(_JUNIT_3, encoding="utf-8")
    (tmp_path / "collected.txt").write_text("tests/test_foo.py: 10\n", encoding="utf-8")
    result = run_junit_recorded_check_command(_make_cli_args(tmp_path))
    assert result.ok is False
    kinds = {f["kind"] for f in result.data["findings"]}
    assert "recorded_vs_collected" in kinds


def test_cli_fails_on_missing_junit_file(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "collected.txt").write_text(_COLLECT_3, encoding="utf-8")
    result = run_junit_recorded_check_command(_make_cli_args(tmp_path))
    assert result.ok is False
    assert "not found" in result.message or "junit" in result.message.lower()


def test_cli_fails_on_missing_collect_file(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "pytest-junit.xml").write_text(_JUNIT_3, encoding="utf-8")
    result = run_junit_recorded_check_command(_make_cli_args(tmp_path))
    assert result.ok is False
    assert "not found" in result.message or "collect" in result.message.lower()


def test_cli_writes_output_file(monkeypatch, tmp_path: Path) -> None:
    _apply_cli_mocks(monkeypatch, tmp_path)
    (tmp_path / "pytest-junit.xml").write_text(_JUNIT_3, encoding="utf-8")
    (tmp_path / "collected.txt").write_text(_COLLECT_3, encoding="utf-8")
    args = _make_cli_args(tmp_path, output="gate_report.txt")
    result = run_junit_recorded_check_command(args)
    assert result.ok is True
    report = (tmp_path / "gate_report.txt").read_text(encoding="utf-8")
    assert "PASSED" in report


def test_no_hardcoded_test_count_in_gate_source() -> None:
    import charlie_work.junit_recorded_gate as mod

    tree = ast.parse(ast.unparse(ast.parse(open(mod.__file__, encoding="utf-8").read())))
    big_literals: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for child in ast.walk(node):
                if isinstance(child, ast.Constant) and isinstance(child.value, int):
                    if child.value > 1000:
                        big_literals.append(child.value)
    assert big_literals == [], (
        f"gate source contains large integer literals {big_literals} -- "
        f"a hardcoded test count would be brittle (rule #9)"
    )


_CI_YML = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def test_ci_gate_steps_use_bash_shell() -> None:
    assert _CI_YML.exists(), f"ci.yml not found at {_CI_YML}"
    workflow = yaml.safe_load(_CI_YML.read_text(encoding="utf-8"))

    shard_steps = {s["name"]: s for s in workflow["jobs"]["tests-shard"]["steps"] if "name" in s}
    assert shard_steps["Run test shard"].get("shell") == "bash"

    tests_steps = {s["name"]: s for s in workflow["jobs"]["Tests"]["steps"] if "name" in s}
    gate_step = next(
        s for n, s in tests_steps.items() if n.startswith("Recorded-vs-collected check")
    )
    assert gate_step.get("shell") == "bash"
    assert "--junit 'junit/pytest-junit-*.xml'" in gate_step["run"]
    assert "--collect head_collect.txt" in gate_step["run"]
