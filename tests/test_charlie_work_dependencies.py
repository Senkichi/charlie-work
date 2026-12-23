from __future__ import annotations

from pathlib import Path

import pytest
from _fakes_github import FakeGitHub
from _fake_transport import FakeAdapter, make_github, ok, sent


def test_detect_prose_only_dependencies_do_not_dispatch_before() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "Do not dispatch before P2-T2/P2-T3 have landed."
    assert detect_prose_only_dependencies(body) is True

    body = "DO NOT DISPATCH BEFORE #123 merges"
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_task_references() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "This depends on P2-T2 and P2-T3."
    assert detect_prose_only_dependencies(body) is True

    body = "Wait for P1-T5 to complete first."
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_wait_for_pr() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "Wait for this PR to merge before starting."
    assert detect_prose_only_dependencies(body) is True

    body = "wait for that PR to land"
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_with_structured_blockers() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "Blocked by #123"
    assert detect_prose_only_dependencies(body) is False
    assert parse_blockers(body) == [123]

    body = "Do not dispatch before P2-T2. Blocked by #123"
    assert detect_prose_only_dependencies(body) is True
    assert parse_blockers(body) == [123]


def test_detect_prose_only_dependencies_no_match() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "This is a normal issue with no dependencies."
    assert detect_prose_only_dependencies(body) is False

    body = "Fix the bug in the authentication module."
    assert detect_prose_only_dependencies(body) is False

    body = ""
    assert detect_prose_only_dependencies(body) is False


def test_detect_prose_only_dependencies_descriptive_task_refs_no_match() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "This implements P2-T4 of the expiry plan."
    assert detect_prose_only_dependencies(body) is False

    body = "fix(expiry): thread careers-match (P2-T4)"
    assert detect_prose_only_dependencies(body) is False

    body = "This task is P2-T3 of the plan."
    assert detect_prose_only_dependencies(body) is False


def test_detect_prose_only_dependencies_ignores_fenced_code_block() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = (
        "This parser parks issues on prose like:\n\n"
        "```python\n"
        "# example: wait for this PR to merge before starting\n"
        "# or 'depends on P2-T2' in a comment\n"
        "```\n"
    )
    assert detect_prose_only_dependencies(body) is False

    body = "```\nDo not dispatch before P2-T2 lands.\n```\n"
    assert detect_prose_only_dependencies(body) is False


def test_detect_prose_only_dependencies_outside_fenced_block_still_fires() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "```text\nexample: wait for this PR to merge\n```\n\nDepends on P2-T2 now.\n"
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_section_after_fenced_block_still_scanned() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "```\ncode\n```\n## Blocked by\n- https://example.com/unreadable\n"
    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_issue_ref_ordering() -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    body = "Do this after #12 lands."
    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is True

    body = "Wait for #12 to merge first."
    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_issue_ref_ordering_variants() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    assert detect_prose_only_dependencies("Wait for #12.") is True
    assert detect_prose_only_dependencies("This requires #12.") is True
    assert detect_prose_only_dependencies("Start only after #12 and #13 land.") is True
    assert detect_prose_only_dependencies("Hold until the fix in #12 is done.") is True
    assert detect_prose_only_dependencies("Land this before #12 ships.") is True
    assert detect_prose_only_dependencies("Depends on #5, see #6 for context") is True


def test_detect_prose_only_dependencies_issue_ref_declared_edge_not_flagged() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    assert (
        detect_prose_only_dependencies("Do this after #12 lands.\n\n## Blocked by\n- #12\n")
        is False
    )
    assert detect_prose_only_dependencies("Wait for #12 to merge first. Blocked by #12") is False
    assert detect_prose_only_dependencies("This depends on #12.") is False
    assert (
        detect_prose_only_dependencies("Wait for #12 to merge first.\n\n## Blocked by\n- #34\n")
        is True
    )
    assert (
        detect_prose_only_dependencies("Wait for #12 and #13 to merge.\n\n## Blocked by\n- #12\n")
        is True
    )


def test_detect_prose_only_dependencies_issue_ref_ordering_quoted() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    assert detect_prose_only_dependencies("Wait for #12 to merge first.") is True
    assert (
        detect_prose_only_dependencies(
            "Example prose that parks an issue:\n\n```\nWait for #12 to merge first.\n```\n"
        )
        is False
    )
    assert (
        detect_prose_only_dependencies("The lint phrase is `wait for #12 to merge first`.")
        is False
    )
    assert (
        detect_prose_only_dependencies(
            'Authors write "wait for #12 to merge first" to park a ticket.'
        )
        is False
    )
    assert (
        detect_prose_only_dependencies("> Wait for #12 to merge first.\nNormal body line.")
        is False
    )
    assert (
        detect_prose_only_dependencies(
            'The comment says "Ignored until #575 lands" — #575 has landed. Update it.'
        )
        is False
    )


def test_detect_prose_only_dependencies_existing_patterns_quoted() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    assert (
        detect_prose_only_dependencies('The detector fires on "do not dispatch before" in a body.')
        is False
    )
    assert (
        detect_prose_only_dependencies("The detector fires on `do not dispatch before` in a body.")
        is False
    )
    assert (
        detect_prose_only_dependencies("> do not dispatch before P2-T2 lands.\nNotes below.")
        is False
    )


def test_detect_prose_only_dependencies_quoted_match_skipped_not_fatal() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = "The lint watches for `wait for #12 to merge`.\n\nWait for #34 to merge first."
    assert detect_prose_only_dependencies(body) is True


def test_detect_prose_only_dependencies_ordering_tightening() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    assert (
        detect_prose_only_dependencies("Install only after Senkichi/charlie-work#1540 has landed.")
        is False
    )
    assert detect_prose_only_dependencies("Observed after PR #920 merged.") is False
    assert detect_prose_only_dependencies("The bug was forked before #312 merged.") is False
    assert detect_prose_only_dependencies("Observed after PR #920 in this merged state.") is False
    assert detect_prose_only_dependencies("Do not start until #12 is merged.") is True
    assert detect_prose_only_dependencies("Do not start until #12 has landed.") is True
    assert (
        detect_prose_only_dependencies(
            "This requires a clean tree, careful sequencing, and review (#357)."
        )
        is False
    )
    assert detect_prose_only_dependencies("This issue does not wait for #207.") is False
    assert (
        detect_prose_only_dependencies("Check after #9 whether the result is incomplete") is False
    )
    assert detect_prose_only_dependencies("Verified against main after #990's merge.") is False
    assert detect_prose_only_dependencies("Field created_at after the #1500 merge.") is False
    assert detect_prose_only_dependencies("Dispatch after #336 and #329 merge.") is True
    assert detect_prose_only_dependencies("Hold until #12's dependents merge.") is True
    assert detect_prose_only_dependencies("Hold until the #12 merge completes.") is True
    assert detect_prose_only_dependencies("Start after the #12 PR merges.") is True
    assert detect_prose_only_dependencies("Do not start until the #12 fix merges.") is True
    assert detect_prose_only_dependencies("Hold until the #12 work merges.") is True
    assert detect_prose_only_dependencies("Land after the #12 change merges.") is True
    assert detect_prose_only_dependencies("Hold until the #12 PR merges and CI is green.") is True
    assert detect_prose_only_dependencies("Ship after the #12 merges.") is True


def test_detect_prose_only_dependencies_ordering_negation_boundary() -> None:
    from charlie_work.github import detect_prose_only_dependencies

    assert detect_prose_only_dependencies("Skip the casino wait for #12 to finish.") is True
    assert detect_prose_only_dependencies("It will no longer wait for #12.") is False
    assert detect_prose_only_dependencies("This issue cannot wait for #12.") is False
    assert detect_prose_only_dependencies("This issue doesn't wait for #12.") is False
    assert detect_prose_only_dependencies("Do not merge before #12 lands.") is True
    assert detect_prose_only_dependencies("It is not until #12 lands that we can ship.") is True


_GENERATED_FOOTER = "_Generated by [Claude Code](https://claude.ai/code)_"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("## Blocked by\n\nNone\n", id="none-only"),
        pytest.param("## Blocked by\n\nNone\n\n---\n", id="none-then-break"),
        pytest.param(
            "## Blocked by\n\nNone\n\n---\nplain footer\n",
            id="plain-footer-after-break",
        ),
        pytest.param(
            f"## Blocked by\n\nNone\n\n---\n{_GENERATED_FOOTER}\n",
            id="generated-footer-after-dash-break",
        ),
        pytest.param(
            f"## Blocked by\n\nNone\n\n## Notes\n{_GENERATED_FOOTER}\n",
            id="generated-footer-after-heading",
        ),
        pytest.param(
            f"## Blocked by\n\nNone\n\n***\n{_GENERATED_FOOTER}\n",
            id="generated-footer-after-asterisk-break",
        ),
        pytest.param(
            f"## Blocked by\n\nNone\n\n___\n{_GENERATED_FOOTER}\n",
            id="generated-footer-after-underscore-break",
        ),
    ],
)
def test_blocker_section_thematic_break_cases(body: str) -> None:
    from charlie_work.github import detect_prose_only_dependencies, parse_blockers

    assert parse_blockers(body) == []
    assert detect_prose_only_dependencies(body) is False


@pytest.mark.parametrize("break_line", ["---", "***", "___"])
def test_blocker_section_prose_above_thematic_break_still_held(break_line: str) -> None:
    from charlie_work.github import detect_prose_only_dependencies

    body = f"## Blocked by\n\nWait for #12 to merge first.\n\n{break_line}\n{_GENERATED_FOOTER}\n"
    assert detect_prose_only_dependencies(body) is True

    footer_only = f"## Blocked by\n\nNone\n\n{break_line}\n{_GENERATED_FOOTER}\n"
    assert detect_prose_only_dependencies(footer_only) is False


@pytest.mark.parametrize("break_line", ["---", "***", "___"])
def test_blocker_section_refs_above_thematic_break_parse_below_do_not(
    break_line: str,
) -> None:
    from charlie_work.github import parse_blockers

    body = f"## Blocked by\n- #12\n#13\n\n{break_line}\n- #14\n#15\n"
    assert parse_blockers(body) == [12, 13]


def test_github_dependencies_404_tolerance(tmp_path: Path) -> None:
    from charlie_work.github import get_github_issue_dependencies

    class FakeGitHubWith404(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.dependencies_response = {"message": "Not Found", "status": 404}

    fake_gh = FakeGitHubWith404()
    result = get_github_issue_dependencies(fake_gh, 123)
    assert result == []


def test_github_dependencies_transient_error_fail_open(tmp_path: Path) -> None:
    from charlie_work.github import get_github_issue_dependencies
    from unittest.mock import patch

    class FakeGitHubWithTransientError(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.dependencies_response = None

    fake_gh = FakeGitHubWithTransientError()

    with patch("charlie_work.github_capabilities.issues.logger") as mock_logger:
        result = get_github_issue_dependencies(fake_gh, 123)
        assert result == []
        assert any(
            "returned None" in str(call.args[0]) for call in mock_logger.warning.call_args_list
        )


def test_github_dependencies_successful_parse(tmp_path: Path) -> None:
    from charlie_work.github import get_github_issue_dependencies

    class FakeGitHubWithDependencies(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.dependencies_response = [
                {"number": 100, "url": "https://example.test/issues/100"},
                {"number": 200, "url": "https://example.test/issues/200"},
            ]

    fake_gh = FakeGitHubWithDependencies()
    result = get_github_issue_dependencies(fake_gh, 123)
    assert result == [100, 200]


def test_get_github_issue_dependencies_caches_successful_result_per_pass(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.github import get_github_issue_dependencies

    adapter = FakeAdapter("http", [ok([{"number": 200}])])
    gh, http, _ = make_github(tmp_path, http=adapter)

    first = get_github_issue_dependencies(gh, 100)
    second = get_github_issue_dependencies(gh, 100)

    assert first == [200]
    assert second == [200]
    assert len(http.api_requests) == 1
    assert sent(http) == [("GET", "repos/{owner}/{repo}/issues/100/dependencies/blocked_by", None)]

    get_github_issue_dependencies(gh, 101)
    assert len(http.api_requests) == 2

    gh.invalidate_list_cache()
    get_github_issue_dependencies(gh, 100)
    assert len(http.api_requests) == 3


def test_github_dependencies_unexpected_type_fail_open(tmp_path: Path) -> None:
    from charlie_work.github import get_github_issue_dependencies
    from unittest.mock import patch

    class FakeGitHubWithUnexpectedType(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.dependencies_response = "unexpected string"

    fake_gh = FakeGitHubWithUnexpectedType()

    with patch("charlie_work.github_capabilities.issues.logger") as mock_logger:
        result = get_github_issue_dependencies(fake_gh, 123)
        assert result == []
        assert any(
            "unexpected type" in str(call.args[0]) for call in mock_logger.warning.call_args_list
        )
