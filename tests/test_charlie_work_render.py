from __future__ import annotations

from charlie_work.rescue_review import LEGACY_VACUOUS_SUMMARY, render_command
from charlie_work.verdict_parsing import REVIEW_SESSION_SUMMARY_HEADING
from charlie_work.workflow import _render_required_changes_section
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_render_command_templates_list_and_string() -> None:
    values = {"model": "codex", "prompt_path": "/tmp/p.md"}
    assert render_command(
        ("devin", "--model", "{model}", "-p", "--prompt-file", "{prompt_path}"), values
    ) == ["devin", "--model", "codex", "-p", "--prompt-file", "/tmp/p.md"]
    assert render_command("devin --model {model}", values) == "devin --model codex"


def test_render_test_adequacy_section_unit() -> None:
    from charlie_work.janitor import TestAdequacyFacts
    from charlie_work.workflow import render_test_adequacy_section

    assert render_test_adequacy_section(None, ()) == ""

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

    section_no_warnings = render_test_adequacy_section(facts, ())
    assert "Zero recognized assertions" not in section_no_warnings

    facts_exempt = TestAdequacyFacts(
        added_product_loc=100,
        added_test_loc=0,
        assertion_count=0,
        test_files_changed=0,
        untested_product_files=(),
        exempt=True,
        exempt_reason="n/a - pure refactoring",
    )
    section_exempt = render_test_adequacy_section(facts_exempt, ())
    assert (
        'Test-exempt claim: "n/a - pure refactoring" (verify against the diff)' in section_exempt
    )


def test_render_static_probe_section_unit() -> None:
    from charlie_work.diff_coverage_probe import (
        BranchCoverageFinding,
        StaticProbeVerdict,
        UnwiredSymbolFinding,
    )
    from charlie_work.workflow import render_static_probe_section

    assert render_static_probe_section(None) == ""

    clean_section = render_static_probe_section(StaticProbeVerdict())
    assert clean_section == "Static probe: no findings.\n"

    degraded = StaticProbeVerdict(
        warnings=("static probe degraded: branch-coverage heuristic failed: boom",)
    )
    degraded_section = render_static_probe_section(degraded)
    assert "static probe degraded" in degraded_section

    verdict = StaticProbeVerdict(
        branch_findings=(BranchCoverageFinding("src/foo.py", 3, 0, "no_test_adds"),),
        unwired_findings=(UnwiredSymbolFinding("helper", "src/bar.py", "function"),),
    )
    section = render_static_probe_section(verdict)
    assert "Branch-coverage heuristic (W3)" in section
    assert "src/foo.py" in section
    assert "Unwired-symbol probe (W20)" in section
    assert "helper" in section
    assert "src/bar.py" in section


def test_render_required_changes_section_populated_list_unaffected_by_fallback() -> None:
    decision = {
        "decision": "request_changes",
        "summary": "This summary must not appear in the rendered section.",
        "required_changes": ["fix the off-by-one", "add a regression test"],
    }

    section = _render_required_changes_section(decision)

    assert "## Required changes" in section
    assert "- fix the off-by-one" in section
    assert "- add a regression test" in section
    assert "did not record a structured findings list" not in section
    assert "REVIEWER FINDINGS UNAVAILABLE" not in section
    assert "This summary must not appear" not in section


def test_render_required_changes_section_both_empty_renders_escape_hatch() -> None:
    decision = {"decision": "request_changes", "summary": "", "required_changes": []}

    section = _render_required_changes_section(decision)

    assert section.strip() != ""
    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert "is NOT a signal that there is nothing to change" in section
    assert "GitHub" in section


def test_render_required_changes_section_blocked_both_empty_renders_escape_hatch() -> None:
    decision = {"decision": "blocked", "summary": "", "required_changes": []}

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section


def test_render_required_changes_section_vacuous_marker_renders_escape_hatch() -> None:
    decision = {
        "decision": "request_changes",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": [],
        "findings_channel": "vacuous",
    }

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert LEGACY_VACUOUS_SUMMARY not in section


def test_render_required_changes_section_vacuous_marker_fires_for_blocked_too() -> None:
    decision = {
        "decision": "blocked",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": [],
        "findings_channel": "vacuous",
    }

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section


def test_render_required_changes_section_derived_marker_renders_summary_verbatim() -> None:
    prose = "The retry wrapper swallows the exception type; callers cannot distinguish causes."
    decision = {
        "decision": "request_changes",
        "summary": prose,
        "required_changes": [prose],
        "findings_channel": "derived",
    }

    section = _render_required_changes_section(decision)

    assert prose in section
    assert f"- {prose}" not in section
    assert "did not record a structured findings list" in section


def test_render_required_changes_section_derived_marker_suppressed_for_blocked() -> None:
    prose = "Security review flagged an unauthenticated endpoint."
    decision = {
        "decision": "blocked",
        "summary": prose,
        "required_changes": [prose],
        "findings_channel": "derived",
    }

    section = _render_required_changes_section(decision)

    assert section == ""


def test_render_required_changes_section_defangs_live_keyword_in_list_tier() -> None:
    from charlie_work.issue_linking import _CLOSING_KEYWORD_REF

    decision = {
        "decision": "request_changes",
        "summary": "",
        "required_changes": ["this does not fix #649, dig deeper"],
    }

    section = _render_required_changes_section(decision)

    assert "does not fix issue 649" in section
    assert _CLOSING_KEYWORD_REF.search(section) is None, "live keyword survived"


def test_render_required_changes_section_defangs_live_keyword_in_summary_tier() -> None:
    from charlie_work.issue_linking import _CLOSING_KEYWORD_REF

    decision = {
        "decision": "request_changes",
        "summary": "BLOCKER - does not fix #649. Still broken.",
        "required_changes": [],
    }

    section = _render_required_changes_section(decision)

    assert "does not fix issue 649" in section
    assert _CLOSING_KEYWORD_REF.search(section) is None, "live keyword survived"


def test_render_required_changes_section_strips_crash_signature_from_external_findings() -> None:
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": "Reviewer summary text.",
        "required_changes": ["fix the off-by-one"],
        "external_findings": ["A human found a real bug in the retry loop.", crash_body],
    }

    section = _render_required_changes_section(decision)

    assert "A human found a real bug in the retry loop." in section
    assert crash_body not in section
    assert "did not produce a structured verdict" not in section
    assert "## Findings posted on the PR itself" in section, "new_shape must still be True"


def test_render_required_changes_section_all_crash_external_findings_falls_back_to_pointer() -> (
    None
):
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": "",
        "required_changes": ["fix the off-by-one"],
        "external_findings": [crash_body],
    }

    section = _render_required_changes_section(decision)

    assert "fix the off-by-one" in section
    assert crash_body not in section
    assert "## Findings posted on the PR itself" not in section
    assert "none of which reach this brief" in section, (
        "the ordinary external-findings pointer must reappear once external_findings "
        "filters down to empty"
    )


def test_render_required_changes_section_old_shape_strips_crash_signature_from_changes() -> None:
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": "",
        "required_changes": ["fix the off-by-one", crash_body],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert "- fix the off-by-one" in section
    assert crash_body not in section


def test_render_required_changes_section_old_shape_vacuous_all_crash_changes_renders_tier3() -> (
    None
):
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": [crash_body],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert LEGACY_VACUOUS_SUMMARY not in section
    assert crash_body not in section
    assert "did not record a structured findings list" not in section, (
        "must not fall through to the tier-2 verbatim-summary rendering"
    )


def test_render_required_changes_section_old_shape_blank_summary_all_crash_changes_renders_tier3() -> (
    None
):
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": "",
        "required_changes": [crash_body],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert crash_body not in section


def test_render_required_changes_section_old_shape_all_crash_changes_preserves_genuine_summary() -> (
    None
):
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    genuine_summary = (
        "The retry wrapper swallows the exception type; callers cannot distinguish causes."
    )
    decision = {
        "decision": "request_changes",
        "summary": genuine_summary,
        "required_changes": [crash_body],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert genuine_summary in section
    assert crash_body not in section
    assert "REVIEWER FINDINGS UNAVAILABLE" not in section, (
        "a genuine, non-vacuous summary must not be discarded down to tier 3"
    )


def test_render_required_changes_section_vacuous_guard_does_not_drop_populated_external_findings() -> (
    None
):
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    genuine_external_finding = "the retry wrapper swallows the exception type"
    decision = {
        "decision": "request_changes",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": [crash_body],
        "findings_channel": "external",
        "external_findings": [genuine_external_finding],
    }

    section = _render_required_changes_section(decision)

    assert genuine_external_finding in section, (
        "populated external_findings must still be rendered, not dropped by "
        "the vacuous-neutralization guard"
    )
    assert crash_body not in section
    assert "REVIEWER FINDINGS UNAVAILABLE" not in section, (
        "must not fall through to tier 3 and discard the genuine external findings"
    )


def test_render_required_changes_section_tier2_crash_summary_degrades_to_tier3() -> None:
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": crash_body,
        "required_changes": [],
    }

    section = _render_required_changes_section(decision)

    assert crash_body not in section, (
        "tier-2 verbatim emit must not render a crash-signature summary"
    )
    assert "REVIEWER FINDINGS UNAVAILABLE" in section, (
        "must degrade to tier 3 when the summary is a crash body"
    )
    assert "did not record a structured findings list" not in section, (
        "must not fall through to the tier-2 verbatim-summary rendering"
    )


def test_render_required_changes_section_tier2_vacuous_summary_degrades_to_tier3() -> None:
    decision = {
        "decision": "request_changes",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": [],
    }

    section = _render_required_changes_section(decision)

    assert LEGACY_VACUOUS_SUMMARY not in section, (
        "tier-2 verbatim emit must not render the vacuous placeholder"
    )
    assert "REVIEWER FINDINGS UNAVAILABLE" in section, (
        "must degrade to tier 3 when the summary is the vacuous placeholder"
    )
    assert "did not record a structured findings list" not in section


def test_render_required_changes_section_tier2_derived_crash_summary_degrades() -> None:
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    decision = {
        "decision": "request_changes",
        "summary": crash_body,
        "required_changes": [],
        "findings_channel": "derived",
    }

    section = _render_required_changes_section(decision)

    assert crash_body not in section, (
        "derived tier-2 verbatim emit must not render a crash-signature summary"
    )
    assert "REVIEWER FINDINGS UNAVAILABLE" in section, (
        "must degrade to tier 3 when the derived summary is a crash body"
    )
    assert "did not record a structured findings list" not in section


def test_render_required_changes_section_tier2_genuine_summary_still_renders() -> None:
    genuine_summary = (
        "The retry wrapper swallows the exception type; callers cannot distinguish causes."
    )
    decision = {
        "decision": "request_changes",
        "summary": genuine_summary,
        "required_changes": [],
    }

    section = _render_required_changes_section(decision)

    assert genuine_summary in section, "a genuine summary must still render verbatim at tier 2"
    assert "REVIEWER FINDINGS UNAVAILABLE" not in section, (
        "a genuine summary must not be discarded down to tier 3"
    )
