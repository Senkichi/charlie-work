from __future__ import annotations

from charlie_work.rescue_review import LEGACY_VACUOUS_SUMMARY
from charlie_work.issue_linking import _CLOSING_KEYWORD_REF
from charlie_work.workflow import _render_required_changes_section

_POINTER_HEADER = "Also required: findings posted on the PR itself"
_POINTER_PHRASE = "Read the PR's review comments and review threads on GitHub before you start"
_EXTERNAL_SECTION_HEADER = "## Findings posted on the PR itself"


def test_external_findings_tier_renders_list_and_pointer() -> None:
    decision = {
        "decision": "request_changes",
        "summary": "The retry wrapper swallows the exception type.",
        "required_changes": [
            "add a regression test",
            "fix the null check in parse()",
        ],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert "## Required changes" in section
    assert "verified findings posted on the PR itself" in section
    assert "- add a regression test" in section
    assert "- fix the null check in parse()" in section
    assert _POINTER_HEADER in section
    assert section.count(_POINTER_HEADER) == 1
    assert "REVIEWER FINDINGS UNAVAILABLE" not in section


def test_list_tier_contains_pointer_and_keeps_all_items() -> None:
    decision = {
        "decision": "request_changes",
        "summary": "",
        "required_changes": [
            "fix the off-by-one",
            "add a regression test",
            "update the docstring (Fixes #649)",
        ],
    }

    section = _render_required_changes_section(decision)

    assert "## Required changes" in section
    assert "- fix the off-by-one" in section
    assert "- add a regression test" in section
    assert "update the docstring (Fixes issue 649)" in section
    assert _CLOSING_KEYWORD_REF.search(section) is None, "live closing keyword survived"
    assert section.count(_POINTER_HEADER) == 1
    assert _POINTER_PHRASE in section
    assert "REVIEWER FINDINGS UNAVAILABLE" not in section


def test_derived_marker_tier_contains_pointer_and_keeps_summary() -> None:
    prose = "The retry wrapper swallows the exception type (Fixes #649)."
    decision = {
        "decision": "request_changes",
        "summary": prose,
        "required_changes": [prose],
        "findings_channel": "derived",
    }

    section = _render_required_changes_section(decision)

    assert "did not record a structured findings list" in section
    assert "The retry wrapper swallows the exception type (Fixes issue 649)." in section
    assert _CLOSING_KEYWORD_REF.search(section) is None, "live closing keyword survived"
    assert section.count(_POINTER_HEADER) == 1
    assert _POINTER_PHRASE in section


def test_summary_fallback_tier_contains_pointer_and_keeps_summary() -> None:
    prose = "BLOCKER - does not fix #649. The underlying conflict is still unresolved."
    decision = {
        "decision": "request_changes",
        "summary": prose,
        "required_changes": [],
    }

    section = _render_required_changes_section(decision)

    assert "did not record a structured findings list" in section
    assert "does not fix issue 649" in section
    assert "does not fix #649" not in section
    assert _CLOSING_KEYWORD_REF.search(section) is None, "live closing keyword survived"
    assert section.count(_POINTER_HEADER) == 1
    assert _POINTER_PHRASE in section


def test_vacuous_marker_tier_has_no_pointer_duplication() -> None:
    decision = {
        "decision": "request_changes",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": [],
        "findings_channel": "vacuous",
    }

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert LEGACY_VACUOUS_SUMMARY not in section
    assert _POINTER_HEADER not in section
    assert section.count(_POINTER_HEADER) == 0


def test_both_empty_escape_hatch_tier_has_no_pointer_duplication() -> None:
    decision = {"decision": "request_changes", "summary": "", "required_changes": []}

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert "is NOT a signal that there is nothing to change" in section
    assert _POINTER_HEADER not in section
    assert section.count(_POINTER_HEADER) == 0


def test_blocked_both_empty_escape_hatch_tier_has_no_pointer_duplication() -> None:
    decision = {"decision": "blocked", "summary": "", "required_changes": []}

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" in section
    assert _POINTER_HEADER not in section


def test_no_decision_returns_empty_string() -> None:
    assert _render_required_changes_section(None) == ""


def test_non_dict_decision_returns_empty_string() -> None:
    assert _render_required_changes_section("not a dict") == ""  # type: ignore[arg-type]
    assert _render_required_changes_section([1, 2, 3]) == ""  # type: ignore[arg-type]


def test_approved_verdict_returns_empty_string() -> None:
    decision = {
        "decision": "approved",
        "summary": "Looks good.",
        "required_changes": [],
    }

    assert _render_required_changes_section(decision) == ""


def test_blocked_with_both_changes_and_summary_returns_empty_string() -> None:
    decision = {
        "decision": "blocked",
        "summary": "merge conflict, do not re-litigate",
        "required_changes": ["some leftover finding"],
    }

    section = _render_required_changes_section(decision)

    assert section == ""


def test_blocked_with_summary_only_returns_empty_string() -> None:
    decision = {
        "decision": "blocked",
        "summary": "merge conflict, do not re-litigate",
        "required_changes": [],
    }

    section = _render_required_changes_section(decision)

    assert section == ""


def test_derived_with_external_findings_renders_summary_verbatim_and_external_section() -> None:
    prose = (
        "The retry wrapper swallows the exception type. Callers cannot "
        "distinguish a transient failure from a permanent one, so every "
        "retry loop masks real bugs. This affects the parse() and fetch() "
        "paths alike.\n\nA targeted regression test should cover both."
    )
    decision = {
        "decision": "request_changes",
        "summary": prose,
        "required_changes": [prose],
        "findings_channel": "derived",
        "external_findings": [
            "The migration needs a rollback path before this can land.",
            "Add a changelog entry (Fixes #649).",
        ],
    }

    section = _render_required_changes_section(decision)

    assert prose in section
    assert f"- {prose}" not in section
    assert "did not record a structured findings list" in section
    assert _EXTERNAL_SECTION_HEADER in section
    assert "- The migration needs a rollback path before this can land." in section
    assert "- Add a changelog entry (Fixes issue 649)." in section
    assert _CLOSING_KEYWORD_REF.search(section) is None, "live closing keyword survived"
    assert _POINTER_HEADER not in section
    assert _POINTER_PHRASE not in section
    assert section.count(_EXTERNAL_SECTION_HEADER) == 1


def test_itemized_with_external_findings_renders_both_sections() -> None:
    decision = {
        "decision": "request_changes",
        "summary": "fix A",
        "required_changes": ["fix the off-by-one", "add a regression test"],
        "external_findings": ["The migration needs a rollback path."],
    }

    section = _render_required_changes_section(decision)

    assert "## Required changes" in section
    assert "authoritative list of what must change" in section
    assert "- fix the off-by-one" in section
    assert "- add a regression test" in section
    assert _EXTERNAL_SECTION_HEADER in section
    assert "- The migration needs a rollback path." in section
    assert _POINTER_HEADER not in section


def test_old_shape_external_channel_renders_unchanged_with_pointer() -> None:
    decision = {
        "decision": "request_changes",
        "summary": "The retry wrapper swallows the exception type.",
        "required_changes": [
            "add a regression test",
            "The migration needs a rollback path.",
        ],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert "## Required changes" in section
    assert "verified findings posted on the PR itself" in section
    assert "- add a regression test" in section
    assert "- The migration needs a rollback path." in section
    assert _POINTER_HEADER in section
    assert section.count(_POINTER_HEADER) == 1
    assert _EXTERNAL_SECTION_HEADER not in section


def test_vacuous_with_external_findings_still_replaces_not_separate_section() -> None:
    decision = {
        "decision": "request_changes",
        "summary": LEGACY_VACUOUS_SUMMARY,
        "required_changes": ["The migration needs a rollback path."],
        "findings_channel": "external",
    }

    section = _render_required_changes_section(decision)

    assert "REVIEWER FINDINGS UNAVAILABLE" not in section
    assert LEGACY_VACUOUS_SUMMARY not in section
    assert "- The migration needs a rollback path." in section
    assert "verified findings posted on the PR itself" in section
    assert _EXTERNAL_SECTION_HEADER not in section
