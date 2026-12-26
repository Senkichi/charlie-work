from __future__ import annotations

from pathlib import Path


def test_review_template_contains_test_adequacy_section_placeholder() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "$test_adequacy_section" in text, (
        "review.md must contain $test_adequacy_section placeholder"
    )


def test_review_template_contains_hollow_test_heuristics() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "Asserts only that a mock/stub was called, without asserting on real behavior" in text
    assert "Re-asserts a constant the code already hardcodes" in text
    assert "Contains an assertion that cannot fail" in text
    assert "Never imports or exercises the changed symbol" in text


def test_review_template_contains_new_approval_criteria_bullet() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "Every non-exempt changed behavior has a genuine regression test" in text


def test_review_template_retains_existing_test_bullet() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "Tests or a strong no-test rationale are present" in text


def test_review_template_contains_exemption_scrutiny_instruction() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "If a `Test-exempt:` reason is present above, treat it as a claim to verify" in text
    assert "not a fact to accept" in text


def test_review_template_contains_self_report_distrust_rule() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "## Do not trust the PR's self-report" in text
    assert "never by itself downgrades a finding's severity" in text


def test_review_template_contains_investigation_discipline() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "do not otherwise crawl the broader codebase" in text
    assert "Do not\nre-run the full test suite to confirm results already reported by CI" in text


def test_review_template_contains_calibration_section() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "## Calibration" in text
    assert "Tag every finding Critical, Important, or Minor" in text
    assert "label it\nplan-mandated" in text
    assert "Acknowledge what was done well before listing issues" in text


def test_review_template_summary_requires_strengths_and_severity_tags() -> None:
    prompts_dir = Path(__file__).resolve().parents[1] / "src" / "charlie_work" / "prompts"
    text = (prompts_dir / "review.md").read_text(encoding="utf-8")

    assert "Strengths — what's done well, specifically" in text
    assert "Findings, each tagged Critical / Important / Minor" in text


def test_review_rendered_with_populated_test_adequacy_section() -> None:
    from charlie_work.janitor import TestAdequacyFacts
    from charlie_work.workflow import render_test_adequacy_section

    facts = TestAdequacyFacts(
        added_product_loc=100,
        added_test_loc=50,
        assertion_count=10,
        test_files_changed=2,
        untested_product_files=("src/foo.py", "src/bar.py"),
        exempt=False,
        exempt_reason="",
    )
    warnings = ("Zero recognized assertions in added test lines",)

    section = render_test_adequacy_section(facts, warnings)

    assert "## Test-adequacy facts (Tier 1, deterministic)" in section
    assert "Added product LOC: 100" in section
    assert "Added test LOC: 50" in section
    assert "Assertion-bearing added test lines: 10" in section
    assert "Test files changed: 2" in section
    assert "Untested product files: src/foo.py, src/bar.py" in section
    assert "Zero recognized assertions in added test lines" in section


def test_review_rendered_with_disabled_test_adequacy_section() -> None:
    from charlie_work.workflow import render_test_adequacy_section

    section = render_test_adequacy_section(None, ())

    assert section == "", "Disabled gate should render empty string"


def test_review_rendered_with_exempt_claim() -> None:
    from charlie_work.janitor import TestAdequacyFacts
    from charlie_work.workflow import render_test_adequacy_section

    facts = TestAdequacyFacts(
        added_product_loc=100,
        added_test_loc=0,
        assertion_count=0,
        test_files_changed=0,
        untested_product_files=(),
        exempt=True,
        exempt_reason="n/a - pure refactoring",
    )

    section = render_test_adequacy_section(facts, ())

    assert 'Test-exempt claim: "n/a - pure refactoring" (verify against the diff)' in section


def test_review_rendered_with_no_untested_files() -> None:
    from charlie_work.janitor import TestAdequacyFacts
    from charlie_work.workflow import render_test_adequacy_section

    facts = TestAdequacyFacts(
        added_product_loc=100,
        added_test_loc=50,
        assertion_count=10,
        test_files_changed=2,
        untested_product_files=(),
        exempt=False,
        exempt_reason="",
    )

    section = render_test_adequacy_section(facts, ())

    assert "Untested product files:" not in section


_REVIEW_MD_VALUES = {
    "pr_number": 1,
    "pr_title": "t",
    "pr_url": "u",
    "issue_number": 2,
    "issue_title": "it",
    "issue_url": "iu",
    "pr_json_path": "p.json",
    "diff_path": "d.patch",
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


def test_rendered_review_prompt_compares_against_context_and_standards() -> None:
    from charlie_work.prompts import render_prompt

    rendered = " ".join(render_prompt("review.md", _REVIEW_MD_VALUES).split())

    assert (
        "Compare the implementation against project invariants in `CLAUDE.md`, "
        "and in `CONTEXT.md` and `CODING_STANDARDS.md` where present."
    ) in rendered


def test_rendered_review_prompt_honours_cited_out_of_scope_claims() -> None:
    from charlie_work.prompts import render_prompt

    rendered = " ".join(render_prompt("review.md", _REVIEW_MD_VALUES).split())

    assert (
        'An "out of scope" claim that cites the issue\'s own "Out of scope" '
        "section, or a file under `.out-of-scope/`, is checked against that "
        "text. When the text supports the claim, it is not a finding. Claims "
        "with no such citation are handled as today."
    ) in rendered
