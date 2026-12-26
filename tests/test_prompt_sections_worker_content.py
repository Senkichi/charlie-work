from __future__ import annotations

import re
from pathlib import Path

from charlie_work.markdown_fence import fenced_block
from charlie_work.prompt_sections import section_variables
from charlie_work.prompt_test_command import prompt_test_command_values
from charlie_work.prompts import render_prompt

from _prompt_sections_fixtures import (
    ISSUE_VALUES,
    TEST_COMMAND_VALUES,
    _render_worker_with_sections,
    unresolved_rendered_identifiers,
)


def test_execution_contract_section_present_and_rendered() -> None:
    sections = section_variables()

    assert "section_execution_contract" in sections
    contract = sections["section_execution_contract"]
    assert contract.startswith("$test_execution_contract ")
    assert "Quote the exact command you ran" in contract

    targeted = TEST_COMMAND_VALUES["test_execution_contract"]
    assert "self-detect from your diff" in targeted
    assert "the default is the targeted command" in targeted
    assert "public function signature" in targeted
    assert "return shape" in targeted
    assert "exception type" in targeted
    assert "DB schema" in targeted
    assert "module re-export" in targeted
    assert "run the **FULL suite** locally at the final head before pushing" in targeted
    assert "For all other diffs, do NOT run the full suite locally" in targeted
    assert "CI runs the same selection or the full suite, and the nightly runs everything" in (
        targeted
    )
    assert TEST_COMMAND_VALUES["full_suite_command"] in targeted

    rendered_contract = contract.replace("$test_execution_contract", targeted)
    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = _render_worker_with_sections(template_name)
        assert rendered_contract in prompt


def test_api_shape_validation_section_present_and_rendered() -> None:
    sections = section_variables()

    assert "section_api_shape_validation" in sections
    validation = sections["section_api_shape_validation"]
    assert "live call transcript" in validation
    assert "signature/docstring" in validation
    assert "tests/fixtures/" in validation

    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert validation in prompt


def test_rework_prompt_includes_conditional_base_merge_instruction() -> None:
    from pathlib import Path

    rework_values = {
        "pr_number": 456,
        "pr_title": "fix: search is broken",
        "pr_url": "https://example.test/pull/456",
        "issue_number": 123,
        "dispatch_note": "Fix the typo in the search function.",
        "dispatch_note_block": fenced_block("Fix the typo in the search function.", "md"),
        "required_changes_section": "",
        "branch_name": "agent/issue-123-fix-search",
        **TEST_COMMAND_VALUES,
    }
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    prompt = render_prompt("rework.md", rework_values, search_dirs=(prompts_dir,))
    normalized = " ".join(prompt.split())

    assert "merge the PR's base branch" in normalized
    assert "If your branch is behind its base or the PR shows a merge conflict" in normalized


def test_rework_prompt_includes_push_then_verify_final_step() -> None:
    from pathlib import Path
    import tempfile

    from charlie_work.workflow import OrchestratorApp
    from charlie_work.config import OrchestratorConfig, DevinConfig
    from charlie_work.paths import runtime_paths

    class MinimalFakeGitHub:
        def __init__(self):
            self.labels_added = []
            self.labels_removed = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            '[project.optional-dependencies]\ndev = ["pytest>=8"]\n',
            encoding="utf-8",
        )
        config = OrchestratorConfig(
            devin=DevinConfig(),
        )
        paths = runtime_paths(tmp_path, config.runtime.state_dir)
        fake_gh = MinimalFakeGitHub()
        app = OrchestratorApp(tmp_path, paths, config, fake_gh)

        pr = {
            "number": 456,
            "title": "fix: search is broken",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
        }

        pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
        pr_dir.mkdir(parents=True, exist_ok=True)
        rework_path = app._write_rework_prompt(pr, 123, "Fix the typo in the search function.")
        from charlie_work import instrumentation

        instrumentation.close_db(paths.state_file)

        prompt = rework_path.read_text(encoding="utf-8")

        assert "## FINAL STEP — push, verify, and report" in prompt
        assert "Committing locally is NOT done" in prompt
        assert "uv run --extra dev pytest <impacted test files> -q --tb=short" in prompt
        assert "test_<touched_module>" not in prompt
        assert "git push origin agent/issue-123-fix-search" in prompt
        final_step = prompt.split("## FINAL STEP", 1)[-1]
        assert "gh pr view" not in final_step
        assert "gh pr edit" not in final_step
        assert "gh pr comment" not in final_step
        assert "git ls-remote origin agent/issue-123-fix-search" in prompt
        assert "git rev-parse HEAD" in prompt
        assert '"head_sha"' in prompt
        assert ".worker-outcome.json" in prompt
        assert not unresolved_rendered_identifiers(prompt), (
            f"Unresolved placeholders found in rendered prompt:\n{prompt}"
        )


def test_worker_prompt_includes_push_then_verify() -> None:
    prompt = _render_worker_with_sections("worker.md")

    assert "Committing locally is NOT done" in prompt
    assert "git push origin agent/issue-123-fix-search" in prompt
    assert "git ls-remote origin agent/issue-123-fix-search" in prompt
    assert "git rev-parse HEAD" in prompt
    assert ".worker-outcome.json" in prompt
    assert "gh pr view agent/issue-123-fix-search --json headRefOid" not in prompt


def test_claude_code_worker_prompt_includes_push_then_verify() -> None:
    prompt = _render_worker_with_sections("worker_claude_code.md")

    assert "Committing locally is NOT done" in prompt
    assert "git push -u origin agent/issue-123-fix-search" in prompt
    assert "git ls-remote origin agent/issue-123-fix-search" in prompt
    assert "git rev-parse HEAD" in prompt
    assert ".worker-outcome.json" in prompt
    assert "gh pr view agent/issue-123-fix-search --json headRefOid" not in prompt


def test_worker_prompts_never_instruct_gh_pr_create() -> None:
    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "Open the pull request with `gh pr create`" not in prompt
        assert "Open the PR (see requirements below)" not in prompt
        assert "do not run `gh pr create`" in prompt
        assert "pr_title" in prompt
        assert "pr_body" in prompt


def test_worker_and_rework_templates_contain_identical_canonical_test_command() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    sections_dir = prompts_dir / "worker_sections"

    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        text = (prompts_dir / template_name).read_text(encoding="utf-8")
        assert "$targeted_test_command" in text, (
            f"Template {template_name} does not reference $targeted_test_command"
        )
        assert "uv run --extra" not in text, f"Template {template_name} hardcodes a runner"
        assert "test_<touched_module>" not in text, (
            f"Template {template_name} still names the flat test_<touched_module>.py shape"
        )
    contract = (sections_dir / "execution_contract.md").read_text(encoding="utf-8")
    assert "$test_execution_contract" in contract
    assert "uv run --extra" not in contract
    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        text = (prompts_dir / template_name).read_text(encoding="utf-8")
        assert "$section_execution_contract" in text


def test_rendered_worker_prompts_contain_canonical_test_command(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\n'
        '[project.optional-dependencies]\ndev = ["pytest>=8"]\n',
        encoding="utf-8",
    )
    values = {**ISSUE_VALUES, **prompt_test_command_values("", tmp_path)}
    canonical_command = "uv run --extra dev pytest <impacted test files> -q --tb=short"
    full_suite = "(`uv run --extra dev pytest -q --tb=short`)"

    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = render_prompt(template_name, values)
        assert canonical_command in prompt, (
            f"Rendered {template_name} does not contain the canonical test command. "
            f"Expected to find: {canonical_command}"
        )
        assert full_suite in prompt, (
            f"Rendered {template_name} does not carry the derived full-suite command. "
            f"Expected to find: {full_suite}"
        )
        assert "test_<touched_module>" not in prompt


def test_rendered_worker_prompts_require_completion_report_with_command_and_count() -> None:
    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "Quote the exact command you ran" in prompt
        assert "collected/passed count" in prompt
        assert "300 collected, 300 passed" in prompt


def test_rendered_worker_prompt_qualified_test_bullet() -> None:
    prompt = _render_worker_with_sections("worker.md", variants=("skills",))

    qualified_bullet = "`/test` - Run the test suite and verify all tests pass (only if it wraps the canonical command below)"
    assert qualified_bullet in prompt, (
        f"Qualified /test bullet not found in rendered worker.md. "
        f"Expected to find: {qualified_bullet}"
    )

    bare_test_pattern = r"^- `/test`[^\(]*$"
    bare_test_matches = re.findall(bare_test_pattern, prompt, re.MULTILINE)
    assert not bare_test_matches, (
        f"Found bare /test bullet(s) without qualification in rendered worker.md: {bare_test_matches}"
    )


def test_worker_and_rework_templates_contain_body_reconciliation_requirement() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    body_reconciliation_text = "After verifying the push, re-read your PR body and make every claim literally true at the pushed head"
    rework_reconciliation_text = (
        "re-derive your PR body and make every claim literally true at the pushed head"
    )

    for template_name in ("worker.md", "worker_claude_code.md"):
        text = (prompts_dir / template_name).read_text(encoding="utf-8")
        assert body_reconciliation_text in text, (
            f"Template {template_name} does not contain the body-reconciliation requirement. "
            f"Expected to find: {body_reconciliation_text}"
        )
    rework_text = (prompts_dir / "rework.md").read_text(encoding="utf-8")
    assert rework_reconciliation_text in rework_text, (
        "Template rework.md does not contain the body-reconciliation requirement. "
        f"Expected to find: {rework_reconciliation_text}"
    )


def test_worker_prompts_require_git_ls_remote_push_verification() -> None:
    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "git ls-remote origin agent/issue-123-fix-search" in prompt
        assert "git rev-parse HEAD" in prompt
        assert "retry the push" in prompt


def test_worker_prompts_require_config_parity_check() -> None:
    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "config example file" in prompt
        assert "counterpart" in prompt
        assert "parity tests" in prompt


def test_worker_prompts_require_ruff_preflight_before_commit() -> None:
    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "uv run ruff check ." in prompt
        assert "uv run ruff format ." in prompt
        assert "Before committing" in prompt


def test_worker_prompts_require_parallel_investigation() -> None:
    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "fan out independent investigation" in prompt
        assert "in parallel" in prompt


def test_worker_prompts_require_body_checklist_revalidation() -> None:
    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "including the checklist" in prompt


def test_worker_prompts_contain_no_merge_contract() -> None:
    sections = section_variables()
    assert "section_no_merge_contract" in sections
    contract = sections["section_no_merge_contract"]
    assert "Your deliverable ENDS at pushing the branch and opening the PR" in contract
    assert "gh pr merge" in contract
    assert "never" in contract.lower()

    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "## No-merge contract" in prompt
        assert "Your deliverable ENDS at pushing the branch and opening the PR" in prompt


def test_worker_prompts_contain_conventional_commit_title_instruction() -> None:
    for template_name in ("worker.md", "worker_claude_code.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "Conventional-Commits format" in prompt


def test_worker_prompts_contain_execution_contract() -> None:
    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "Execution contract (self-detect from your diff)" in prompt
        assert "run the **FULL suite** locally at the final head before pushing" in prompt


def test_worker_prompts_contain_widened_containment_clause() -> None:
    for template_name in ("worker.md", "worker_claude_code.md", "rework.md"):
        prompt = _render_worker_with_sections(template_name)
        assert "**Containment:**" in prompt
        assert "any path outside the assigned worktree root" in prompt


def test_rework_template_references_scope_contract_section() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "rework.md").read_text(encoding="utf-8")

    assert "$section_scope_contract" in text


def test_rework_template_severity_aware_required_behavior() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "rework.md").read_text(encoding="utf-8")
    normalized = " ".join(text.split())

    assert "Critical and Important items are mandatory" in normalized
    assert "a Minor item may be skipped only if you say so explicitly" in normalized
    assert "Address every Critical and Important finding directly" not in normalized


def test_worker_prompts_name_context_md_in_the_read_step() -> None:
    for template_name in ("worker.md", "worker_claude_code.md", "worker_local.md"):
        prompt = " ".join(_render_worker_with_sections(template_name).split())
        assert "`CONTEXT.md` (where present)" in prompt, (
            f"Rendered {template_name} does not name CONTEXT.md in its read step"
        )


def test_worker_prompts_hedge_repo_docs_in_the_read_step() -> None:
    for template_name in ("worker.md", "worker_claude_code.md", "worker_local.md"):
        prompt = " ".join(_render_worker_with_sections(template_name).split())
        assert "`CLAUDE.md` (where present)" in prompt, (
            f"Rendered {template_name} instructs an unconditional CLAUDE.md read"
        )
        assert "Read `CLAUDE.md`," not in prompt

    for template_name in ("worker.md", "worker_local.md"):
        prompt = " ".join(_render_worker_with_sections(template_name).split())
        assert "`CONTRIBUTING.md` (where present)" in prompt, (
            f"Rendered {template_name} instructs an unconditional CONTRIBUTING.md read"
        )


def test_worker_prompts_bind_out_of_scope_records() -> None:
    for template_name in (
        "worker.md",
        "worker_claude_code.md",
        "worker_local.md",
        "rework.md",
        "rework_local.md",
    ):
        prompt = " ".join(_render_worker_with_sections(template_name).split())
        assert (
            "The issue's `Out of scope` section, and any `.out-of-scope/` "
            "record it cites, binds like the rest of the issue."
        ) in prompt, f"Rendered {template_name} is missing the out-of-scope binding bullet"
