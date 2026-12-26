from __future__ import annotations

import charlie_work.github as github_module
import charlie_work.github_body_scan as body_scan


def test_github_reexports_body_scanners_by_identity() -> None:
    for name in (
        "issue_numbers_mentioned_by_pr",
        "parse_blockers",
        "detect_prose_only_dependencies",
    ):
        assert getattr(github_module, name) is getattr(body_scan, name), name
        assert getattr(github_module, name).__module__ == "charlie_work.github_body_scan"


def test_body_scanners_still_importable_from_github() -> None:
    from charlie_work.github import (  # noqa: F401
        detect_prose_only_dependencies,
        issue_numbers_mentioned_by_pr,
        parse_blockers,
    )
