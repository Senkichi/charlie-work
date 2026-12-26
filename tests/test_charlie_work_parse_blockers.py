from __future__ import annotations

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_parse_blockers_extracts_single_blocker() -> None:
    from charlie_work.github import parse_blockers

    body = "This issue is blocked by #743"
    blockers = parse_blockers(body)
    assert blockers == [743]


def test_parse_blockers_extracts_multiple_blockers() -> None:
    from charlie_work.github import parse_blockers

    body = "Blocked by #743, #744"
    blockers = parse_blockers(body)
    assert blockers == [743, 744]


def test_parse_blockers_handles_various_patterns() -> None:
    from charlie_work.github import parse_blockers

    assert parse_blockers("Depends on #123") == [123]

    assert parse_blockers("Blocked-by: #456") == [456]

    assert parse_blockers("BLOCKED BY #789") == [789]
    assert parse_blockers("depends on #100") == [100]


def test_parse_blockers_returns_empty_for_no_blockers() -> None:
    from charlie_work.github import parse_blockers

    assert parse_blockers("No blockers here") == []
    assert parse_blockers("") == []
    assert parse_blockers(None) == []


def test_parse_blockers_deduplicates() -> None:
    from charlie_work.github import parse_blockers

    body = "Blocked by #123, #123, #456"
    blockers = parse_blockers(body)
    assert blockers == [123, 456]


def test_parse_blockers_ignores_downstream_reference_to_self() -> None:
    from charlie_work.github import parse_blockers

    body = (
        "## Dependencies\n\n"
        "None — greenfield, no blockers. Downstream: #168 (fleet status), "
        "#169 (global concurrency budget), and #170 (fleet dispatch) all "
        "build on this registry and are blocked by #159.\n\n"
        "_Filed from the fleet-management & worker-supervision design._\n"
    )
    assert parse_blockers(body) == []


def test_parse_blockers_quoted_backtick_phrase_does_not_self_block() -> None:
    from charlie_work.github import parse_blockers

    body = (
        "## Symptom\n\n"
        "The parser flaps on #887 and #888.\n\n"
        "Their bodies contain the trigger phrase:\n\n"
        "`blocked by #886`\n\n"
        "which the parser reads as a self-declaration.\n"
    )
    assert parse_blockers(body) == []


def test_parse_blockers_quoted_double_quote_phrase_does_not_self_block() -> None:
    from charlie_work.github import parse_blockers

    body = (
        "## Symptom\n\n"
        'The parser sees the literal phrase "blocked by #886" in #887\'s '
        "body and misreads it as a self-declaration.\n"
    )
    assert parse_blockers(body) == []


def test_parse_blockers_forward_foreign_ref_does_not_self_block() -> None:
    from charlie_work.github import parse_blockers

    body = (
        "## Symptom\n\n"
        "The trigger phrase blocked by #886 (see #887) appears verbatim in "
        "the upstream body.\n"
    )
    assert parse_blockers(body) == []


def test_parse_blockers_genuine_declaration_still_gates() -> None:
    from charlie_work.github import parse_blockers

    assert parse_blockers("This issue is blocked by #743") == [743]
    assert parse_blockers("Blocked by #743, #744") == [743, 744]
    assert parse_blockers("Depends on #123") == [123]
    assert parse_blockers("Blocked-by: #456") == [456]
    body = "## Summary\n\nFix the parser.\n\nBlocked by #886\n"
    assert parse_blockers(body) == [886]


def test_parse_blockers_stray_backtick_elsewhere_does_not_swallow_declaration() -> None:
    from charlie_work.github import parse_blockers

    body = "TODO: fix the `broken thing.\nBlocked by #159\nSee also `foo`.\n"
    assert parse_blockers(body) == [159]


def test_parse_blockers_stray_double_quote_elsewhere_does_not_swallow_declaration() -> None:
    from charlie_work.github import parse_blockers

    body = 'The error was "connection refused.\nBlocked by #743\nThen it said "done".\n'
    assert parse_blockers(body) == [743]


def test_parse_blockers_fenced_code_block_does_not_self_gate() -> None:
    from charlie_work.github import parse_blockers

    body = (
        "## Symptom\n\n"
        "The upstream issue's body contains:\n\n"
        "```python\n"
        "blocked by #886\n"
        "```\n\n"
        "which the parser used to misread as a self-declaration.\n"
    )
    assert parse_blockers(body) == []


def test_parse_blockers_fenced_code_block_tilde_fence_does_not_self_gate() -> None:
    from charlie_work.github import parse_blockers

    body = "## Example\n\n~~~\nblocked by #886\n~~~\n"
    assert parse_blockers(body) == []


def test_parse_blockers_fenced_block_with_language_tag_does_not_self_gate() -> None:
    from charlie_work.github import parse_blockers

    body = "## Repro\n\n```bash\n$ echo 'blocked by #886'\n```\n"
    assert parse_blockers(body) == []


def test_parse_blockers_genuine_declaration_outside_fenced_block_still_gates() -> None:
    from charlie_work.github import parse_blockers

    body = "## Summary\n\nFix the parser.\n\n```python\nblocked by #886\n```\n\nBlocked by #743\n"
    assert parse_blockers(body) == [743]


def test_parse_blockers_heading_section_list_items() -> None:
    from charlie_work.github import parse_blockers

    body = "## Blocked by\n- #12 (schema migration)\n- #14 after #9 lands\n"
    assert parse_blockers(body) == [12, 14]


def test_parse_blockers_heading_section_multi_ref_item() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    assert parse_blockers("## Blocked by\n- #12, #13\n") == [12, 13]
    assert parse_blockers("## Blocked by\n- #12 and #13\n") == [12, 13]
    assert parse_blockers("## Blocked by\n- #12, #13, and #14\n") == [12, 13, 14]
    assert parse_blockers("## Blocked by\n- #12, #13 (schema migrations)\n") == [12, 13]
    assert parse_blockers("## Blocked by\n#20, #21\n") == [20, 21]
    assert parse_blockers("## Blocked by\n- #14 after #9 lands\n") == [14]
    assert detect_prose_only_dependencies("## Blocked by\n- #12, #13\n") is False


def test_parse_blockers_heading_section_level_3_with_colon() -> None:
    from charlie_work.github import parse_blockers

    body = "### Depends on:\n- #7\n"
    assert parse_blockers(body) == [7]


def test_parse_blockers_heading_section_all_levels_and_variants() -> None:
    from charlie_work.github import parse_blockers

    for hashes in ("#", "##", "###", "####", "#####", "######"):
        assert parse_blockers(f"{hashes} Blocked by\n- #5\n") == [5]
    assert parse_blockers("   ## Blocked-by\n- #6\n") == [6]
    assert parse_blockers("## blocked by\n- #7\n") == [7]
    assert parse_blockers("    ## Blocked by\n- #8\n") == []


def test_parse_blockers_heading_section_none_sentinel() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "### Depends on:\nNone (can start immediately)\n- #8\n"
    assert parse_blockers(body) == [8]
    assert detect_prose_only_dependencies(body) is False

    body = "## Blocked by\n- n/a\n- #9\n"
    assert parse_blockers(body) == [9]
    assert detect_prose_only_dependencies(body) is False


def test_parse_blockers_heading_section_all_list_markers() -> None:
    from charlie_work.github import parse_blockers

    body = "## Blocked by\n- #1\n* #2\n+ #3\n1. #4\n"
    assert parse_blockers(body) == [1, 2, 3, 4]


def test_parse_blockers_heading_section_bare_ref_line() -> None:
    from charlie_work.github import parse_blockers

    body = "## Blocked by\n#20\n"
    assert parse_blockers(body) == [20]


def test_parse_blockers_heading_section_inline_form_parses_normally() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "## Blocked by\n- #1\nSome prose. Depends on #9.\n"
    assert parse_blockers(body) == [1, 9]
    assert detect_prose_only_dependencies(body) is False


def test_parse_blockers_unreadable_section_item_flags_prose_only() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "## Blocked by\n- https://github.com/other/repo/issues/7\n"
    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is True

    body = "## Blocked by\n- owner/repo#7\n"
    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is True

    body = "## Depends on\nSome free prose about dependencies.\n"
    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is True


def test_parse_blockers_parent_section_never_contributes() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "## Blocked by\n- #3\n\n## Parent\n#20\n"
    assert parse_blockers(body) == [3]
    assert detect_prose_only_dependencies(body) is False


def test_parse_blockers_inline_colon_form() -> None:
    from charlie_work.github import parse_blockers

    assert parse_blockers("Blocked by: #3, #4") == [3, 4]
    assert parse_blockers("blocked by:#8") == [8]


def test_parse_blockers_blockquoted_inline_ignored() -> None:
    from charlie_work.github import parse_blockers

    assert parse_blockers("> Blocked by #5") == []
    assert parse_blockers("  > Depends on #6") == []
    assert parse_blockers("see docs > blocked by #7") == [7]


def test_parse_blockers_blockquote_lines_inside_section_contribute_nothing() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "## Blocked by\n- #1\n> - #2\n> #3\n"
    assert parse_blockers(body) == [1]
    assert detect_prose_only_dependencies(body) is False


def test_parse_blockers_heading_section_inside_fenced_block_ignored() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "## Blocked by\n- #1\n```text\n## Blocked by\n- #5\n```\n"
    assert parse_blockers(body) == [1]
    assert detect_prose_only_dependencies(body) is False


def test_parse_blockers_section_closed_by_next_heading() -> None:
    from charlie_work.github import parse_blockers

    body = "## Blocked by\n- #5\n\n## Notes\n- #6\n"
    assert parse_blockers(body) == [5]


def test_parse_blockers_section_closed_by_fenced_block() -> None:
    from charlie_work.github import parse_blockers

    body = "## Blocked by\n- #5\n```\n- #6\n```\n- #7\n"
    assert parse_blockers(body) == [5]


def test_parse_blockers_section_blank_line_does_not_close() -> None:
    from charlie_work.github import parse_blockers

    body = "## Blocked by\n- #5\n\n- #6\n"
    assert parse_blockers(body) == [5, 6]


def test_parse_blockers_non_blocker_heading_does_not_open_section() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "## Blocked by\n- #2\n\n## Not blocked by anything\n- #5\n"
    assert parse_blockers(body) == [2]
    assert detect_prose_only_dependencies(body) is False
