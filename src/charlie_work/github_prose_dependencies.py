from __future__ import annotations

import re

from . import markdown_fence

_CLAUSE_BOUNDARY_CHARS = ".!?\n"

_CODE_SPAN_RE = re.compile(r"(`+)(.+?)(\1)", flags=re.DOTALL)
_DOUBLE_QUOTE_SPAN_RE = re.compile(r'"([^"]*)"')

_ISSUE_REF_RUN = r"#\d+(?:[ \t]*(?:,[ \t]*(?:and[ \t]+)?|and[ \t]+)#\d+)*"

_PROSE_DEPENDENCY_PATTERNS = [
    re.compile(r"do\s+not\s+dispatch\s+before", flags=re.IGNORECASE),
    re.compile(r"depends\s+on\s+[^.\n]*P\d+-T\d+", flags=re.IGNORECASE),
    re.compile(
        r"wait\s+for\s+[^.\n]*P\d+-T\d+[^.\n]*(?:land|merge|complete|done|ship)",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:before|until|after)\s+[^.\n]*P\d+-T\d+[^.\n]*(?:land|merge|complete|done|ship)",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"wait\s+for\s+(?:this|that|these|those)?\s*(?:PR|merge|land)",
        flags=re.IGNORECASE,
    ),
]

_ORDERING_REF_RUN = r"(?<![\w/])" + _ISSUE_REF_RUN
_ORDERING_ISSUE_REF_RE = re.compile(r"(?<![\w/])#\d+")
_COMPLETION_VERB = (
    r"\b(?:lands?|merges?|completes?|done|ships?)\b"
    r"|\b(?:is|are|be|been|being|has|have|gets?|getting|to)\s+"
    r"(?:fully\s+|both\s+|all\s+)?"
    r"\b(?:lands?|landed|landing|merges?|merged|merging"
    r"|completes?|completed|completing|ships?|shipped|shipping|done)\b"
)
_NEGATED_ORDERING_RE = re.compile(
    r"(?:\b(?:cannot|not|never|no)\s+|n't\s+)(?:longer\s+)?$", flags=re.IGNORECASE
)
_ORDERING_ISSUE_REF_PATTERNS = [
    (
        re.compile(
            rf"\bwait\s+for\b[^.\n#,;]{{0,40}}?({_ORDERING_REF_RUN})",
            flags=re.IGNORECASE,
        ),
        True,
    ),
    (
        re.compile(
            rf"\b(?:depends\s+on|requires)\b[^.\n#,;]{{0,40}}?({_ORDERING_REF_RUN})",
            flags=re.IGNORECASE,
        ),
        True,
    ),
    (
        re.compile(
            rf"\b(?:before|until|after)\b[^.\n#,;]{{0,50}}?({_ORDERING_REF_RUN})"
            rf"[^.\n,;:]{{0,80}}?(?:{_COMPLETION_VERB})",
            flags=re.IGNORECASE,
        ),
        False,
    ),
]

_MERGE_NOUN_DETERMINER_RE = re.compile(
    r"\b(?:the|a|an|this|that|these|those|its|their|our)\s+$", flags=re.IGNORECASE
)
_POSSESSIVE_CLITIC_RE = re.compile(r"^[ \t]*['’]s[ \t]+merge\b", flags=re.IGNORECASE)
_SINGULAR_MERGE_AFTER_REF_RE = re.compile(r"^[ \t]*merge\b", flags=re.IGNORECASE)
_BARE_MERGE_TOKEN_RE = re.compile(r"\bmerges?$", flags=re.IGNORECASE)
_COMPLETION_VERB_RE = re.compile(_COMPLETION_VERB, flags=re.IGNORECASE)


def _is_noun_merge_match(text: str, match: re.Match[str]) -> bool:
    if _BARE_MERGE_TOKEN_RE.search(match.group(0)) is None:
        return False
    after_ref = text[match.end(1) :]
    if not (
        _POSSESSIVE_CLITIC_RE.match(after_ref)
        or (
            _SINGULAR_MERGE_AFTER_REF_RE.match(after_ref)
            and _MERGE_NOUN_DETERMINER_RE.search(text[match.start() : match.start(1)])
        )
    ):
        return False
    tail = text[match.end() : match.end(1) + 80]
    stop = re.search(r"[.\n,;:]", tail)
    if stop:
        tail = tail[: stop.start()]
    for verb in _COMPLETION_VERB_RE.finditer(tail):
        if _BARE_MERGE_TOKEN_RE.fullmatch(verb.group(0)) is None:
            return False
    return True


def _inside_code_span(text: str, start: int, end: int) -> bool:
    for m in _CODE_SPAN_RE.finditer(text):
        if m.start(2) <= start and end <= m.end(2):
            return True
    return False


def _inside_quoted_span(text: str, start: int, end: int) -> bool:
    for m in _DOUBLE_QUOTE_SPAN_RE.finditer(text):
        if m.start(1) <= start and end <= m.end(1):
            return True
    return False


def _inside_quoted_prose(text: str, start: int, end: int) -> bool:
    line_start = text.rfind("\n", 0, start) + 1
    if _is_blockquote_line(text[line_start:start]):
        return True
    clause_start, clause_end = _clause_bounds(text, start, end)
    clause = text[clause_start:clause_end]
    return _inside_code_span(
        clause, start - clause_start, end - clause_start
    ) or _inside_quoted_span(clause, start - clause_start, end - clause_start)


def _clause_bounds(text: str, match_start: int, match_end: int) -> tuple[int, int]:
    start_boundary = max(text.rfind(ch, 0, match_start) for ch in _CLAUSE_BOUNDARY_CHARS)
    start = start_boundary + 1 if start_boundary != -1 else 0
    end_candidates = [text.find(ch, match_end) for ch in _CLAUSE_BOUNDARY_CHARS]
    end_candidates = [p for p in end_candidates if p != -1]
    end = min(end_candidates) if end_candidates else len(text)
    return start, end


def _is_blockquote_line(line: str) -> bool:
    return markdown_fence.is_blockquote_marker(line, max_indent=None)
