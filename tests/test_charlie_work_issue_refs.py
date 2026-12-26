from __future__ import annotations

from charlie_work.github import (
    issue_numbers_mentioned_by_pr,
    label_names,
)


def test_label_names_accepts_gh_shape() -> None:
    issue = {"labels": [{"name": "automated-ready"}, {"name": "agent:in-progress"}]}

    assert label_names(issue) == {"automated-ready", "agent:in-progress"}


def test_issue_numbers_mentioned_by_pr_matches_issue_reference() -> None:
    pr = {
        "title": "fix(scope): reap sidecar files on session exit (issue #113)",
        "body": "This PR addresses issue #113. PR #181 is an unrelated refactor.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == {113}


def test_issue_numbers_mentioned_by_pr_ignores_fenced_code_blocks() -> None:
    pr = {
        "title": "docs: add example",
        "body": "Example:\n```\n# see issue #113 for context\n```\nNo real reference here.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == set()


def test_issue_numbers_mentioned_by_pr_ignores_blockquoted_lines() -> None:
    pr = {
        "title": "chore: reply to review",
        "body": "> unlike issue #113, this one is fine\n\nAddressed the other comments.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == set()


def test_issue_numbers_mentioned_by_pr_desync_fence_with_inner_backticks() -> None:
    pr = {
        "title": "",
        "body": (
            "See the fenced-block helper below.\n\n"
            "```python\n"
            'example = "```see issue #42```"  # sample text in a docstring\n'
            "# NOTE: this comment about issue #555 is CODE, not prose\n"
            "```\n"
        ),
    }

    assert issue_numbers_mentioned_by_pr(pr) == set()


def test_issue_numbers_mentioned_by_pr_mention_after_fenced_block_still_counts() -> None:
    pr = {
        "title": "",
        "body": "```\nissue #42 lives in a code sample\n```\nReal mention: issue #7.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == {7}


def test_issue_numbers_mentioned_by_pr_ignores_tilde_fenced_block() -> None:
    pr = {"title": "", "body": "~~~\nsee issue #42\n~~~\n"}

    assert issue_numbers_mentioned_by_pr(pr) == set()


def test_issue_numbers_mentioned_by_pr_ignores_inline_code_span() -> None:
    pr = {
        "title": "",
        "body": "match `issue #42` or ```issue #43``` in code, not issue #9",
    }

    assert issue_numbers_mentioned_by_pr(pr) == {9, 42}


def test_issue_numbers_mentioned_by_pr_dot_in_code_span_keeps_later_mention() -> None:
    pr = {
        "title": "",
        "body": "`worktree.py` covers it (issue #5) and `foo` too.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == {5}


def test_issue_numbers_mentioned_by_pr_suppresses_visibility_qualified_mentions() -> None:
    pr = {
        "title": "docs: qualify bare issue refs",
        "body": "Rewrote to private issue #391; also internal issue #42.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == set()


def test_issue_numbers_mentioned_by_pr_suppresses_slug_qualified_mentions() -> None:
    pr = {"title": "", "body": "see issue owner/repo#7 and owner/repo issue #8"}

    assert issue_numbers_mentioned_by_pr(pr, current_repo="me/mine") == set()
    assert issue_numbers_mentioned_by_pr(pr, current_repo="owner/repo") == {7, 8}


def test_issue_numbers_mentioned_by_pr_suppresses_managed_repo_qualifier() -> None:
    pr = {"title": "", "body": "tracked as sibling-repo issue #10"}

    assert issue_numbers_mentioned_by_pr(pr, other_repo_names={"sibling-repo"}) == set()
    assert issue_numbers_mentioned_by_pr(
        pr, current_repo="me/sibling-repo", other_repo_names={"sibling-repo"}
    ) == {10}


def test_issue_numbers_mentioned_by_pr_unqualified_and_generic_qualifiers_still_match() -> None:
    pr = {
        "title": "fix(scope): reap sidecar files (issue #113)",
        "body": "This PR addresses issue #114 and the issue #115 too.",
    }

    assert issue_numbers_mentioned_by_pr(pr) == {113, 114, 115}


def test_issue_numbers_mentioned_by_pr_determiner_prose_qualifiers_still_match() -> None:
    pr = {
        "title": "chore: close out the quarter's stragglers",
        "body": (
            "Filed a private issue #42 for the credential rotation, "
            "an internal issue #43 covers the staging rollout, and "
            "this sibling-repo issue #44 tracks the shared-client work."
        ),
    }

    assert issue_numbers_mentioned_by_pr(pr, other_repo_names={"sibling-repo"}) == {
        42,
        43,
        44,
    }


def test_issue_numbers_mentioned_by_pr_qualifier_position_still_suppresses() -> None:
    pr = {
        "title": "",
        "body": (
            "tracked as private issue #42, moved to sibling-repo issue #44, "
            "and the owner/repo issue #8"
        ),
    }

    assert issue_numbers_mentioned_by_pr(pr, other_repo_names={"sibling-repo"}) == set()


def test_defang_closing_keywords_strips_live_keyword_but_keeps_number_legible() -> None:
    from charlie_work.github import defang_closing_keywords
    from charlie_work.issue_linking import _CLOSING_KEYWORD_REF

    text = "does not fix #649"
    defanged = defang_closing_keywords(text)

    assert _CLOSING_KEYWORD_REF.search(defanged) is None
    assert "649" in defanged, "issue number must remain legible to a human"
    assert defanged == "does not fix issue 649"


def test_defang_closing_keywords_preserves_non_keyword_hash_refs() -> None:
    from charlie_work.github import defang_closing_keywords

    assert defang_closing_keywords("see #5 for context") == "see #5 for context"
    assert defang_closing_keywords("related to issue #5") == "related to issue #5"
    assert (
        defang_closing_keywords("Closes #1 and also fixes #2")
        == "Closes issue 1 and also fixes issue 2"
    )
