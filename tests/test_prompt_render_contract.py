from __future__ import annotations

import ast
import inspect
import json
import re
import string
from collections.abc import Iterable
from pathlib import Path

import pytest
from _src_ast import parsed, source_text

from charlie_work import layout
from charlie_work.config import DispatchConfig, OrchestratorConfig, RuntimeConfig
from charlie_work.paths import runtime_paths
from charlie_work.prompt_sections import section_variables
from charlie_work.prompts import (
    TEMPLATE_DIR,
    render_prompt,
    resolve_template,
)
from charlie_work.workflow import OrchestratorApp, _write_rework_prompt

from _prompt_render_contract_fixtures import (
    REVIEW_LOCAL_MD_SUPPLIED_KEYS,
    REVIEW_MD_SUPPLIED_KEYS,
)
from _prompt_sections_fixtures import unresolved_rendered_identifiers

_NEVER_RENDERED_TEMPLATES = {"orchestrator.md", "fleet_burndown.md"}


def _template_placeholders(template_name: str) -> set[str]:
    text = (TEMPLATE_DIR / template_name).read_text(encoding="utf-8")
    sections = section_variables()
    identifiers = set(string.Template(text).get_identifiers())
    expanded = set(identifiers)
    for key in identifiers & set(sections):
        expanded |= set(string.Template(sections[key]).get_identifiers())
    return expanded


def _unresolved_placeholders_in_output(rendered: str) -> set[str]:
    return unresolved_rendered_identifiers(rendered)


def _assert_no_default_state_dir_literal(rendered: str, *, template_name: str) -> None:
    normalized = rendered.replace("\\", "/")
    assert layout.DEFAULT_STATE_DIR not in normalized, (
        f"{template_name} rendered output contains the default state-dir "
        f"literal {layout.DEFAULT_STATE_DIR!r} despite runtime.state_dir "
        f"being overridden -- the template must derive every path from "
        f"supplied values, never hardcode the default"
    )


def _fake_issue(number: int = 1) -> dict[str, object]:
    return {
        "number": number,
        "title": "Fake issue title",
        "url": f"https://example.test/issues/{number}",
        "body": "Fake issue body.",
    }


def test_worker_md_renders_via_real_writer(tmp_path: Path) -> None:
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    prompt_path = app._write_worker_prompt(_fake_issue())

    rendered = prompt_path.read_text(encoding="utf-8")
    assert not _unresolved_placeholders_in_output(rendered), (
        "rendered prompt still contains an unresolved $placeholder"
    )
    _assert_no_default_state_dir_literal(rendered, template_name="worker.md")


def test_worker_claude_code_md_renders_via_real_writer(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(worker_template="worker_claude_code.md"),
        runtime=RuntimeConfig(state_dir="custom-state"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    prompt_path = app._write_worker_prompt(_fake_issue())

    rendered = prompt_path.read_text(encoding="utf-8")
    assert not _unresolved_placeholders_in_output(rendered), (
        "rendered prompt still contains an unresolved $placeholder"
    )
    _assert_no_default_state_dir_literal(rendered, template_name="worker_claude_code.md")


def test_worker_local_md_renders_via_real_writer(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(worker_template="worker_local.md"),
        runtime=RuntimeConfig(state_dir="custom-state"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    prompt_path = app._write_worker_prompt(_fake_issue())

    rendered = prompt_path.read_text(encoding="utf-8")
    assert not _unresolved_placeholders_in_output(rendered), (
        "rendered prompt still contains an unresolved $placeholder"
    )
    _assert_no_default_state_dir_literal(rendered, template_name="worker_local.md")


def test_rework_md_renders_via_real_writer_with_no_prior_decision(tmp_path: Path) -> None:
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))
    state_file = runtime_paths(tmp_path, config.runtime.state_dir).state_file
    pr = {
        "number": 2,
        "title": "Fake PR title",
        "url": "https://example.test/pull/2",
        "headRefName": "agent/issue-1-fake",
    }

    prompt_path = _write_rework_prompt(state_file, pr, 1, "A dispatch note.", config)

    rendered = prompt_path.read_text(encoding="utf-8")
    assert not _unresolved_placeholders_in_output(rendered), (
        "rendered prompt still contains an unresolved $placeholder"
    )
    _assert_no_default_state_dir_literal(rendered, template_name="rework.md")


def test_rework_md_renders_via_real_writer_with_required_changes(tmp_path: Path) -> None:
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))
    state_file = runtime_paths(tmp_path, config.runtime.state_dir).state_file
    pr_dir = state_file.parent / "prs" / "pr-3"
    pr_dir.mkdir(parents=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "needs work",
                "required_changes": ["Fix the thing."],
            }
        ),
        encoding="utf-8",
    )
    pr = {
        "number": 3,
        "title": "Fake PR title",
        "url": "https://example.test/pull/3",
        "headRefName": "agent/issue-1-fake",
    }

    prompt_path = _write_rework_prompt(state_file, pr, 1, "A dispatch note.", config)

    rendered = prompt_path.read_text(encoding="utf-8")
    assert not _unresolved_placeholders_in_output(rendered), (
        "rendered prompt still contains an unresolved $placeholder"
    )
    _assert_no_default_state_dir_literal(rendered, template_name="rework.md")


def test_rework_local_md_renders_via_real_writer(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        runtime=RuntimeConfig(state_dir="custom-state"),
        dispatch=DispatchConfig(rework_template="rework_local.md"),
    )
    state_file = runtime_paths(tmp_path, config.runtime.state_dir).state_file
    pr = {
        "number": 5,
        "title": "Fake local issue",
        "headRefName": "agent/issue-5-fake",
        "local": True,
    }

    prompt_path = _write_rework_prompt(state_file, pr, 5, "A dispatch note.", config)

    rendered = prompt_path.read_text(encoding="utf-8")
    assert not _unresolved_placeholders_in_output(rendered), (
        "rendered prompt still contains an unresolved $placeholder"
    )
    _assert_no_default_state_dir_literal(rendered, template_name="rework_local.md")


def test_worker_writer_rejects_flat_override_without_no_merge_contract(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingNoMergeContractError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "worker.md").write_text(
        "# Worker Task\n\nGo fix the issue. No safety sections here.\n"
        "$issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    with pytest.raises(MissingNoMergeContractError) as exc_info:
        app._write_worker_prompt(_fake_issue())
    assert "issue #714" in str(exc_info.value)


def test_worker_writer_rejects_flat_override_without_conventional_title(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingConventionalTitleError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "worker.md").write_text(
        "# Worker Task\n\n"
        "## No-merge contract\n\n"
        "Your deliverable ENDS at pushing the branch and opening the PR.\n\n"
        "## PR requirements\n\n"
        "- Title format: `Fix #$issue_number: <short title>`.\n"
        "$issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    with pytest.raises(MissingConventionalTitleError) as exc_info:
        app._write_worker_prompt(_fake_issue())
    assert "issue #715" in str(exc_info.value)


def test_worker_writer_rejects_flat_override_without_execution_contract(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingExecutionContractError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "worker.md").write_text(
        "# Worker Task\n\n"
        "## No-merge contract\n\n"
        "Your deliverable ENDS at pushing the branch and opening the PR.\n\n"
        "## PR requirements\n\n"
        "- Title format: Conventional-Commits format (`type(scope): description`).\n"
        "Never run the full local suite as your gate -- CI runs the full "
        "matrix on push and is the sole authority on wider regressions.\n"
        "$issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    with pytest.raises(MissingExecutionContractError) as exc_info:
        app._write_worker_prompt(_fake_issue())
    assert "issue #717" in str(exc_info.value)


def test_rework_writer_rejects_flat_override_without_no_merge_contract(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingNoMergeContractError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "rework.md").write_text(
        "# Rework Task\n\nFix the PR. No safety sections here.\n"
        "$pr_number $pr_title $pr_url $issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    state_file = tmp_path / ".var" / "charlie-work" / "state.json"
    pr = {
        "number": 2,
        "title": "Fake PR title",
        "url": "https://example.test/pull/2",
        "headRefName": "agent/issue-1-fake",
    }

    with pytest.raises(MissingNoMergeContractError) as exc_info:
        _write_rework_prompt(state_file, pr, 1, "A dispatch note.", config)
    assert "issue #714" in str(exc_info.value)


def test_rework_writer_rejects_flat_override_without_execution_contract(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingExecutionContractError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "rework.md").write_text(
        "# Rework Task\n\n"
        "## No-merge contract\n\n"
        "Your deliverable ENDS at pushing the branch and opening the PR.\n"
        "Never run the full local suite as your gate -- CI runs the full "
        "matrix on push and is the sole authority on wider regressions.\n"
        "$pr_number $pr_title $pr_url $issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    state_file = tmp_path / ".var" / "charlie-work" / "state.json"
    pr = {
        "number": 2,
        "title": "Fake PR title",
        "url": "https://example.test/pull/2",
        "headRefName": "agent/issue-1-fake",
    }

    with pytest.raises(MissingExecutionContractError) as exc_info:
        _write_rework_prompt(state_file, pr, 1, "A dispatch note.", config)
    assert "issue #717" in str(exc_info.value)


def test_worker_writer_rejects_flat_override_without_scratch_dir(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingSessionScratchDirError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "worker.md").write_text(
        "# Worker Task\n\n"
        "## No-merge contract\n\n"
        "Your deliverable ENDS at pushing the branch and opening the PR.\n\n"
        "## PR requirements\n\n"
        "- Title format: Conventional-Commits format (`type(scope): description`).\n\n"
        "Execution contract (self-detect from your diff): run the **FULL "
        "suite** locally at the final head before pushing.\n\n"
        "**Containment:** All file edits happen in the assigned worktree; "
        "never modify any path outside the assigned worktree root.\n"
        "$issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    with pytest.raises(MissingSessionScratchDirError) as exc_info:
        app._write_worker_prompt(_fake_issue())
    assert "issue #1780" in str(exc_info.value)


def test_rework_writer_rejects_flat_override_without_scratch_dir(
    tmp_path: Path,
) -> None:
    from charlie_work.prompts import MissingSessionScratchDirError

    override_dir = tmp_path / "prompts"
    override_dir.mkdir()
    (override_dir / "rework.md").write_text(
        "# Rework Task\n\n"
        "## No-merge contract\n\n"
        "Your deliverable ENDS at pushing the branch and opening the PR.\n\n"
        "Execution contract (self-detect from your diff): run the **FULL "
        "suite** locally at the final head before pushing.\n\n"
        "**Containment:** All file edits happen in the assigned worktree; "
        "never modify any path outside the assigned worktree root.\n"
        "$pr_number $pr_title $pr_url $issue_number $branch_name\n",
        encoding="utf-8",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override_dir)))
    state_file = tmp_path / ".var" / "charlie-work" / "state.json"
    pr = {
        "number": 2,
        "title": "Fake PR title",
        "url": "https://example.test/pull/2",
        "headRefName": "agent/issue-1-fake",
    }

    with pytest.raises(MissingSessionScratchDirError) as exc_info:
        _write_rework_prompt(state_file, pr, 1, "A dispatch note.", config)
    assert "issue #1780" in str(exc_info.value)


_PINNED_KEY_SETS = {
    "review.md": REVIEW_MD_SUPPLIED_KEYS,
    "review_local.md": REVIEW_LOCAL_MD_SUPPLIED_KEYS,
}


def test_pinned_templates_placeholders_are_subset_of_real_caller_keys() -> None:
    for template_name, supplied_keys in _PINNED_KEY_SETS.items():
        required = _template_placeholders(template_name)
        missing = required - supplied_keys
        assert not missing, (
            f"{template_name} references placeholder(s) {sorted(missing)} that its "
            f"real caller (see the comment above its entry in _PINNED_KEY_SETS) does "
            f"not supply -- this is the issue #589 bug class: a template drifted out "
            f"of sync with the values its production caller actually provides."
        )


def test_pinned_templates_actually_render_against_real_caller_keys() -> None:
    for template_name, supplied_keys in _PINNED_KEY_SETS.items():
        values = {key: f"<{key}>" for key in supplied_keys}
        rendered = render_prompt(template_name, values)
        assert not _unresolved_placeholders_in_output(rendered), (
            f"{template_name} rendered with an unresolved $placeholder despite strict "
            f"mode -- investigate before trusting this contract test"
        )


def test_review_md_renders_with_production_paths_and_no_state_dir_literal(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    pr_dir = paths.prs / "pr-42"

    values = {
        "pr_number": 42,
        "pr_title": "Fake PR title",
        "pr_url": "https://example.test/pull/42",
        "issue_number": 7,
        "issue_title": "Fake issue title",
        "issue_url": "https://example.test/issues/7",
        "pr_json_path": pr_dir / "pr.json",
        "diff_path": pr_dir / "diff.patch",
        "janitor_section": "",
        "test_adequacy_section": "",
        "static_probe_section": "",
        "series_units_section": "",
        "production_caller_rule": "**Name the production caller.**",
        "diff_size_section": "",
        "ci_status_section": "",
        "collect_gate_exemption_section": "",
        "over_cap_section": "",
        "attachment_budget_section": "",
        "prior_review_section": "",
        "incremental_review_procedure": "",
    }
    assert set(values) == REVIEW_MD_SUPPLIED_KEYS

    rendered = render_prompt("review.md", values)

    assert not _unresolved_placeholders_in_output(rendered), (
        "review.md rendered with an unresolved $placeholder against production-shaped values"
    )
    normalized = rendered.replace("\\", "/")
    normalized = normalized.replace(str(tmp_path).replace("\\", "/"), "<TMP>")
    assert layout.DEFAULT_STATE_DIR not in normalized, (
        f"review.md rendered output contains the default state-dir literal "
        f"{layout.DEFAULT_STATE_DIR!r} despite runtime.state_dir being "
        f"overridden to 'custom-state' -- the template must derive every "
        f"path from supplied values, never hardcode the default"
    )


def test_review_md_repo_local_override_render_with_no_state_dir_literal(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(runtime=RuntimeConfig(state_dir="custom-state"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    pr_dir = paths.prs / "pr-42"

    values = {
        "pr_number": 42,
        "pr_title": "Fake PR title",
        "pr_url": "https://example.test/pull/42",
        "issue_number": 7,
        "issue_title": "Fake issue title",
        "issue_url": "https://example.test/issues/7",
        "pr_json_path": pr_dir / "pr.json",
        "diff_path": pr_dir / "diff.patch",
        "janitor_section": "",
        "test_adequacy_section": "",
        "static_probe_section": "",
        "series_units_section": "",
        "production_caller_rule": "**Name the production caller.**",
        "diff_size_section": "",
        "ci_status_section": "",
        "collect_gate_exemption_section": "",
        "over_cap_section": "",
        "attachment_budget_section": "",
        "prior_review_section": "",
        "incremental_review_procedure": "",
    }
    assert set(values) == REVIEW_MD_SUPPLIED_KEYS

    override_dir = tmp_path / "repo-local-prompts"
    override_dir.mkdir()
    (override_dir / "review.md").write_text(
        (TEMPLATE_DIR / "review.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    assert resolve_template("review.md", search_dirs=(override_dir,)) == (
        override_dir / "review.md"
    ), "repo-local review.md override was not selected by resolve_template"

    rendered = render_prompt("review.md", values, search_dirs=(override_dir,))

    assert not _unresolved_placeholders_in_output(rendered), (
        "repo-local review.md rendered with an unresolved $placeholder"
    )
    normalized = rendered.replace("\\", "/")
    normalized = normalized.replace(str(tmp_path).replace("\\", "/"), "<TMP>")
    assert layout.DEFAULT_STATE_DIR not in normalized, (
        f"repo-local review.md contains the default state-dir literal "
        f"{layout.DEFAULT_STATE_DIR!r} -- the repo-local override must "
        f"derive every path from supplied values, never hardcode the default"
    )


_COVERED_TEMPLATES = {
    "worker.md",
    "worker_claude_code.md",
    "worker_local.md",
    "rework.md",
    "rework_local.md",
    *_PINNED_KEY_SETS,
}


def test_every_shipped_template_is_covered_by_this_contract() -> None:
    shipped = {path.name for path in TEMPLATE_DIR.glob("*.md")}
    uncovered = shipped - _COVERED_TEMPLATES - _NEVER_RENDERED_TEMPLATES
    assert not uncovered, (
        f"new template(s) {sorted(uncovered)} added to prompts/ with no "
        f"render-contract coverage in this file -- add a case for its real "
        f"caller (Case A: drive the writer directly; Case B: pin the "
        f"caller's key set with a cited file:line)"
    )


_CITATION_EXPECTATIONS: dict[str, tuple[str, ...]] = {
    "OrchestratorApp._write_worker_prompt": ("def _write_worker_prompt",),
    "OrchestratorApp.intake": ("self._write_worker_prompt(full_issue",),
    "_write_rework_prompt": ("def _write_rework_prompt",),
    "_render_rework_prompt": ("def _render_rework_prompt",),
    "_render_required_changes_section": ("def _render_required_changes_section",),
    "OrchestratorApp.review": (
        '"review.md"',
        "pr_dir = self.paths.prs",
    ),
    "OrchestratorApp._render": ("search_dirs=self.prompt_dirs, variants=variants",),
}

_CITATION_RE = re.compile(r"workflow\.py::([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)")

_STALE_LINE_CITATION_RE = re.compile(r"workflow\.py:\d+(?:-\d+)?\b")


def _resolve_cited_symbol_spans(
    citation_keys: Iterable[str],
) -> tuple[dict[str, tuple[int, int]], list[str]]:
    import charlie_work.workflow as workflow_module

    orchestrator_cls = workflow_module.OrchestratorApp

    combined_lines: list[str] = []
    file_index: dict[str, tuple[int, dict[str, tuple[int, int]]]] = {}
    symbol_spans: dict[str, tuple[int, int]] = {}

    def _index_file(path: str) -> tuple[int, dict[str, tuple[int, int]]]:
        cached = file_index.get(path)
        if cached is not None:
            return cached
        text = source_text(Path(path))
        offset = len(combined_lines)
        combined_lines.extend(text.splitlines())
        entry = (offset, _resolve_symbols(parsed(Path(path))))
        file_index[path] = entry
        return entry

    for key in citation_keys:
        head, sep, attr = key.partition(".")
        if sep and head == orchestrator_cls.__name__:
            target = getattr(orchestrator_cls, attr, None)
        elif sep:
            target = None
        else:
            target = getattr(workflow_module, key, None)
        if target is None:
            continue
        target = inspect.unwrap(target)
        src_file = inspect.getsourcefile(target)
        if src_file is None:
            continue
        offset, spans = _index_file(src_file)
        local = spans.get(getattr(target, "__qualname__", ""))
        if local is None:
            continue
        symbol_spans[key] = (local[0] + offset, local[1] + offset)

    return symbol_spans, combined_lines


def _resolve_symbols(tree: ast.Module) -> dict[str, tuple[int, int]]:
    occurrences: dict[str, list[tuple[int, int]]] = {}

    def walk(node: ast.AST, stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualname = ".".join(stack + [child.name])
                occurrences.setdefault(qualname, []).append((child.lineno, child.end_lineno))
                walk(child, stack + [child.name])
            else:
                walk(child, stack)

    walk(tree, [])
    return {name: spans[0] for name, spans in occurrences.items() if len(spans) == 1}


def _collect_citation_failures(
    source_lines: list[str],
    expectations: dict[str, tuple[str, ...]],
    symbol_spans: dict[str, tuple[int, int]],
    wf_lines: list[str],
) -> list[str]:
    failures: list[str] = []

    for line_no, line in enumerate(source_lines, 1):
        if _STALE_LINE_CITATION_RE.search(line):
            failures.append(
                f"line {line_no}: found an old-style absolute-line-number "
                f"citation ({line.strip()!r}) -- issue #1213 replaced these "
                f"with `workflow.py::<Symbol.path>` references; convert it "
                f"instead of reintroducing a line-anchored citation"
            )

    found: set[str] = set()

    for line_no, line in enumerate(source_lines, 1):
        for match in _CITATION_RE.finditer(line):
            symbol = match.group(1)
            found.add(symbol)
            markers = expectations.get(symbol)
            if markers is None:
                failures.append(
                    f"line {line_no}: citation workflow.py::{symbol} has no "
                    f"entry in _CITATION_EXPECTATIONS -- add one with the "
                    f"marker substring(s) its span must contain"
                )
                continue
            span = symbol_spans.get(symbol)
            if span is None:
                failures.append(
                    f"line {line_no}: citation workflow.py::{symbol} does not "
                    f"resolve to exactly one function/method/class in "
                    f"workflow.py -- it was either renamed/removed, or the "
                    f"name is ambiguous (defined more than once) and needs a "
                    f"more specific qualified path"
                )
                continue
            start, end = span
            cited_text = "\n".join(wf_lines[start - 1 : end])
            for marker in markers:
                if marker not in cited_text:
                    failures.append(
                        f"line {line_no}: citation workflow.py::{symbol} "
                        f"(currently workflow.py:{start}-{end}) expected to "
                        f"contain {marker!r} but it does not appear anywhere "
                        f"in that symbol's source"
                    )

    orphaned = set(expectations) - found
    for symbol in sorted(orphaned):
        failures.append(
            f"_CITATION_EXPECTATIONS has entry for workflow.py::{symbol} but "
            f"no matching citation appears in this file -- update or remove "
            f"the expectation"
        )

    return failures


def test_workflow_py_citations_are_not_stale() -> None:
    symbol_spans, combined_lines = _resolve_cited_symbol_spans(_CITATION_EXPECTATIONS)

    this_file = Path(__file__)
    this_src = this_file.read_text(encoding="utf-8").splitlines()

    failures = _collect_citation_failures(
        this_src, _CITATION_EXPECTATIONS, symbol_spans, combined_lines
    )

    assert not failures, (
        "stale or missing workflow.py symbol citations (issue #1054/#1213 "
        "recurrence guard):\n" + "\n".join(failures)
    )


def test_resolve_symbols_drops_ambiguous_duplicate_qualname() -> None:
    source = (
        "def foo():\n"
        "    return 1\n"
        "\n"
        "\n"
        "def foo():\n"
        "    return 2\n"
        "\n"
        "\n"
        "def unique_top_level():\n"
        "    return 3\n"
    )
    tree = ast.parse(source)

    spans = _resolve_symbols(tree)

    assert "foo" not in spans, (
        "a qualname defined twice (duplicate top-level `def foo`) must be "
        "dropped as ambiguous, not resolved to either definition"
    )

    assert "unique_top_level" in spans
    start, end = spans["unique_top_level"]
    source_lines = source.splitlines()
    assert source_lines[start - 1].strip() == "def unique_top_level():"
    assert source_lines[end - 1].strip() == "return 3"


def test_collect_citation_failures_flags_unresolved_symbol() -> None:
    symbol = "Nonexistent" + ".symbol"
    citation = "workflow.py::" + symbol
    source_lines = [f"# see {citation} for details"]
    expectations = {symbol: ("some marker",)}
    symbol_spans: dict[str, tuple[int, int]] = {}
    wf_lines: list[str] = []

    failures = _collect_citation_failures(source_lines, expectations, symbol_spans, wf_lines)

    assert len(failures) == 1
    assert "does not resolve to exactly one function/method/class" in failures[0]
    assert symbol in failures[0]


def test_collect_citation_failures_flags_stale_line_citation() -> None:
    stale_citation = "workflow.py:" + "123"
    source_lines = [f"# old style: {stale_citation}"]

    failures = _collect_citation_failures(source_lines, {}, {}, [])

    assert len(failures) == 1
    assert "old-style absolute-line-number citation" in failures[0]
    assert stale_citation in failures[0]
