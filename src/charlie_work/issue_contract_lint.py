from __future__ import annotations

import re
from collections.abc import Iterable

from .citation_check import parse_citations
from .github_body_scan import detect_prose_only_dependencies, parse_blockers
from .issue_linking import _CLOSING_KEYWORDS_ALT

_CLOSING_KEYWORD_ISSUE_REF_RE = re.compile(
    r"\b" + _CLOSING_KEYWORDS_ALT + r"\b\s*:?\s*(?:[\w.-]+/[\w.-]+)?#\d+",
    flags=re.IGNORECASE,
)


def lint_issue_body(text: str, expected_blockers: frozenset[int]) -> tuple[str, ...]:
    problems: list[str] = []

    parsed = frozenset(parse_blockers(text))
    expected = frozenset(expected_blockers)
    if parsed != expected:
        problems.append(
            f"blocker set mismatch: body parses to {sorted(parsed)}, expected {sorted(expected)}"
        )

    if detect_prose_only_dependencies(text):
        problems.append(
            "prose-only dependency declaration: the ordering is written in "
            "prose the dispatcher cannot parse; declare it with `Blocked by #N` "
            "lines under a `## Blocked by` heading instead"
        )

    for citation in parse_citations(text):
        problems.append(
            f"path-and-line citation {citation.raw!r}: line numbers rot; "
            "cite the symbol, not the line"
        )

    for match in _CLOSING_KEYWORD_ISSUE_REF_RE.finditer(text):
        problems.append(
            f"closing-keyword issue reference {match.group(0)!r}: an issue "
            "body must not carry auto-close syntax; drop the keyword or the #N"
        )

    return tuple(problems)


def render_blocker_section(blockers: Iterable[int]) -> str:
    numbers = sorted({int(n) for n in blockers})
    lines = ["## Blocked by", ""]
    if numbers:
        lines.extend(f"Blocked by #{n}" for n in numbers)
    else:
        lines.append("None")
    return "\n".join(lines) + "\n"
