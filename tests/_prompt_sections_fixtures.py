from __future__ import annotations

import re
from string import Template

from charlie_work.markdown_fence import fenced_block
from charlie_work.prompt_test_command import prompt_test_command_values
from charlie_work.prompts import TEMPLATE_DIR, render_prompt

TEST_COMMAND_VALUES = dict(prompt_test_command_values("", None))

ISSUE_VALUES = {
    "issue_number": 123,
    "issue_title": "Fix search",
    "issue_url": "https://example.test/issues/123",
    "issue_body": "Body text",
    "issue_body_block": fenced_block("Body text", "md"),
    "branch_name": "agent/issue-123-fix-search",
    "issue_comments": "",
    "module_map": "",
    "attachment_budget": "",
    "pr_number": 456,
    "pr_title": "fix: search is broken",
    "pr_url": "https://example.test/pull/456",
    "dispatch_note": "Fix the typo in the search function.",
    "dispatch_note_block": fenced_block("Fix the typo in the search function.", "md"),
    "required_changes_section": "",
    **TEST_COMMAND_VALUES,
}


def _render_worker_with_sections(template_name: str, variants: tuple[str, ...] = ()) -> str:
    return render_prompt(template_name, ISSUE_VALUES, variants=variants)


_ESCAPED_IDENTIFIER = re.compile(r"\$\$([A-Za-z_][A-Za-z0-9_]*)")


def intentional_rendered_identifiers() -> set[str]:
    identifiers: set[str] = set()
    for source_path in TEMPLATE_DIR.rglob("*.md"):
        identifiers.update(_ESCAPED_IDENTIFIER.findall(source_path.read_text(encoding="utf-8")))
    return identifiers


def unresolved_rendered_identifiers(rendered: str) -> set[str]:
    return set(Template(rendered).get_identifiers()) - intentional_rendered_identifiers()
