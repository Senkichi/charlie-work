from __future__ import annotations

import pytest

from charlie_work.issue_linking import (
    iter_unnegated_closing_keyword_matches,
    linked_issue_number,
)


def test_linked_issue_number_from_branch_body_or_title() -> None:
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-456-fix"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 456
    )
    assert (
        linked_issue_number(
            {"body": "Closes #789"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 789
    )
    assert (
        linked_issue_number(
            {"title": "Fix #321: thing"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 321
    )


def test_linked_issue_number_ignores_unqualified_body_references() -> None:
    body = "Bumps actions/checkout. See dependabot/dependabot-core#2454 for details."

    assert (
        linked_issue_number(
            {"body": body},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        is None
    )


def test_linked_issue_number_rejects_bare_hash_in_attacker_title() -> None:
    assert (
        linked_issue_number(
            {"title": "Refactor everything #1 nicely"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        is None
    )
    assert (
        linked_issue_number(
            {"title": "see #5 for context", "body": "no link"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        is None
    )
    assert (
        linked_issue_number(
            {"title": "Fix #321: thing"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 321
    )
    assert (
        linked_issue_number(
            {"body": "Resolves #7"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 7
    )
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-456-x", "title": "#999"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 456
    )


def test_linked_issue_number_fork_pr_branch_name_does_not_bind() -> None:
    assert (
        linked_issue_number(
            {"headRefName": "issue-42-fix"},
            is_cross_repository=True,
            branch_prefix="agent/issue",
        )
        is None
    )
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-42-fix"},
            is_cross_repository=True,
            branch_prefix="agent/issue",
        )
        is None
    )


def test_linked_issue_number_same_repo_branch_with_prefix_binds() -> None:
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-42-fix"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 42
    )
    assert (
        linked_issue_number(
            {"headRefName": "issue-42-fix"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        is None
    )


def test_linked_issue_number_fork_pr_closing_keyword_does_not_bind() -> None:
    assert (
        linked_issue_number(
            {"body": "Closes #42"},
            is_cross_repository=True,
            branch_prefix="agent/issue",
        )
        is None
    )
    assert (
        linked_issue_number(
            {"title": "Fix #42: security issue"},
            is_cross_repository=True,
            branch_prefix="agent/issue",
        )
        is None
    )


def test_linked_issue_number_same_repo_closing_keyword_binds() -> None:
    assert (
        linked_issue_number(
            {"body": "Closes #42"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 42
    )
    assert (
        linked_issue_number(
            {"title": "Fix #42: security issue"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 42
    )


def test_linked_issue_number_none_treats_as_cross_repository() -> None:
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-42-fix"},
            is_cross_repository=None,
            branch_prefix="agent/issue",
        )
        is None
    )
    assert (
        linked_issue_number(
            {"body": "Closes #42"},
            is_cross_repository=None,
            branch_prefix="agent/issue",
        )
        is None
    )


def test_linked_issue_number_negation_guard_rejects_negated_keyword() -> None:
    assert (
        linked_issue_number(
            {"body": "does not fix #649"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        is None
    )
    assert (
        linked_issue_number(
            {"body": "Fixes #649"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 649
    )


def test_linked_issue_number_negation_guard_table() -> None:
    negated_cases = [
        "doesn't close #1",
        "never resolves #2",
        "without fixing #3",
        "cannot close #4",
        "does not fix #5",
    ]
    for body in negated_cases:
        assert (
            linked_issue_number(
                {"body": body},
                is_cross_repository=False,
                branch_prefix="agent/issue",
            )
            is None
        ), f"expected no binding for negated text: {body!r}"

    non_negated_cases = [
        ("Closes #1", 1),
        ("This resolves #2", 2),
        ("Fixes #5", 5),
    ]
    for body, expected in non_negated_cases:
        assert (
            linked_issue_number(
                {"body": body},
                is_cross_repository=False,
                branch_prefix="agent/issue",
            )
            == expected
        ), f"expected binding to {expected} for non-negated text: {body!r}"

    assert (
        linked_issue_number(
            {"body": "fixing #3"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        is None
    )


@pytest.mark.parametrize(
    "word",
    ["prefix", "prefixes", "suffixed", "unresolved", "enclosed"],
)
def test_closing_keyword_match_requires_leading_word_boundary(word: str) -> None:
    assert list(iter_unnegated_closing_keyword_matches(f"{word} #123")) == []


@pytest.mark.parametrize("text", ["fix", "Fixes", "(closes", "-resolve"])
def test_closing_keyword_match_still_binds_whole_keywords(text: str) -> None:
    matches = list(iter_unnegated_closing_keyword_matches(f"{text} #123"))
    assert len(matches) == 1
    assert int(matches[0].group(1)) == 123


def test_closing_keyword_match_binds_at_line_start() -> None:
    matches = list(iter_unnegated_closing_keyword_matches("\nresolves #123"))
    assert len(matches) == 1
    assert int(matches[0].group(1)) == 123


def test_linked_issue_number_negation_does_not_shadow_later_genuine_match() -> None:
    padded_body = "does not fix #649. " + ("x" * 50) + " Fixes #700"
    assert (
        linked_issue_number(
            {"body": padded_body},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 700
    )


def test_linked_issue_number_validator_rejects_stale_branch_binding() -> None:
    open_issues = frozenset({123, 456})
    validator = lambda n: n in open_issues  # noqa: E731
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-709-stale-branch"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
            branch_issue_validator=validator,
        )
        is None
    )


def test_linked_issue_number_validator_accepts_valid_branch_binding() -> None:
    open_issues = frozenset({123, 456})
    validator = lambda n: n in open_issues  # noqa: E731
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-123-real-issue"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
            branch_issue_validator=validator,
        )
        == 123
    )


def test_linked_issue_number_validator_falls_through_to_closing_keyword() -> None:
    open_issues = frozenset({123})
    validator = lambda n: n in open_issues  # noqa: E731
    assert (
        linked_issue_number(
            {
                "headRefName": "agent/issue-709-stale-branch",
                "body": "Fixes #123",
            },
            is_cross_repository=False,
            branch_prefix="agent/issue",
            branch_issue_validator=validator,
        )
        == 123
    )


def test_linked_issue_number_validator_none_preserves_existing_behavior() -> None:
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-709-stale-branch"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
        )
        == 709
    )


def test_linked_issue_number_validator_does_not_affect_closing_keyword_only() -> None:
    open_issues: frozenset[int] = frozenset()
    validator = lambda n: n in open_issues  # noqa: E731
    assert (
        linked_issue_number(
            {"body": "Fixes #789"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
            branch_issue_validator=validator,
        )
        == 789
    )


def test_linked_issue_number_validator_rejects_then_no_keyword_returns_none() -> None:
    open_issues = frozenset({123})
    validator = lambda n: n in open_issues  # noqa: E731
    assert (
        linked_issue_number(
            {"headRefName": "agent/issue-709-stale-branch", "body": "docs update"},
            is_cross_repository=False,
            branch_prefix="agent/issue",
            branch_issue_validator=validator,
        )
        is None
    )
