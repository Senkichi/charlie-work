from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from . import markdown_fence

from .github_prose_dependencies import (  # noqa: F401  (facade: private domain imports)
    _ISSUE_REF_RUN,
    _NEGATED_ORDERING_RE,
    _ORDERING_ISSUE_REF_PATTERNS,
    _ORDERING_ISSUE_REF_RE,
    _PROSE_DEPENDENCY_PATTERNS,
    _clause_bounds,
    _inside_code_span,
    _inside_quoted_prose,
    _inside_quoted_span,
    _is_blockquote_line,
    _is_noun_merge_match,
)

_FOREIGN_REPO_VISIBILITY_QUALIFIERS = frozenset({"private", "internal"})

_ISSUE_MENTION_DETERMINERS_RE = (
    r"(an|a|the|this|that|these|those|our|my|its|their|your|any|each|every|another|no|such)"
)
_ISSUE_MENTION_RE = re.compile(
    rf"\b(?:{_ISSUE_MENTION_DETERMINERS_RE}\s+)?"
    r"(?:([\w.-]+(?:/[\w.-]+)?)\s+)?issues?\s*(?:([\w.-]+/[\w.-]+))?#(\d+)\b",
    flags=re.IGNORECASE,
)
_BLOCKQUOTE_LINE_RE = re.compile(r"^[ \t]*>.*$", flags=re.MULTILINE)


def _mention_qualifier_is_foreign(
    qualifier: str | None,
    *,
    current_repo: str | None,
    other_repo_names: Iterable[str],
) -> bool:
    if not qualifier:
        return False
    q = qualifier.lower()
    if "/" in qualifier:
        return current_repo is None or q != current_repo.lower()
    current_name = current_repo.rsplit("/", 1)[-1].lower() if current_repo else None
    if current_name is not None and q == current_name:
        return False
    return q in _FOREIGN_REPO_VISIBILITY_QUALIFIERS or q in {
        str(n).lower() for n in other_repo_names
    }


def issue_numbers_mentioned_by_pr(
    pr: dict[str, Any],
    *,
    current_repo: str | None = None,
    other_repo_names: Iterable[str] = (),
) -> set[int]:
    text = f"{pr.get('title', '')}\n{pr.get('body', '')}"
    text = _strip_fenced_blocks(text)
    text = _BLOCKQUOTE_LINE_RE.sub("", text)
    found: set[int] = set()
    for match in _ISSUE_MENTION_RE.finditer(text):
        clause_start, clause_end = _clause_bounds(text, match.start(), match.end())
        if _inside_inline_fence_span(
            text[clause_start:clause_end],
            match.start() - clause_start,
            match.end() - clause_start,
        ):
            continue
        qualifier = match.group(3) or match.group(2)
        if match.group(1) is not None and qualifier and "/" not in qualifier:
            qualifier = None
        if _mention_qualifier_is_foreign(
            qualifier,
            current_repo=current_repo,
            other_repo_names=other_repo_names,
        ):
            continue
        found.add(int(match.group(4)))
    return found


_BLOCKER_PATTERNS = [
    re.compile(r"blocked\s+by\s*:?\s*#\d+(?:\s*,\s*#\d+)*", flags=re.IGNORECASE),
    re.compile(r"depends\s+on\s+#\d+(?:\s*,\s*#\d+)*", flags=re.IGNORECASE),
    re.compile(r"blocked-by:\s*#\d+(?:\s*,\s*#\d+)*", flags=re.IGNORECASE),
]

_ISSUE_REF = re.compile(r"#\d+")

_INLINE_FENCE_SPAN_RE = re.compile(r"(`{3,})(.+?)(\1)", flags=re.DOTALL)

_BLOCKER_HEADING_TEXT_RE = re.compile(
    r"(?:blocked[ \t-]+by|depends[ \t-]+on):?", flags=re.IGNORECASE
)
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.)[ \t]+(.*)$")
_NONE_SENTINEL_RE = re.compile(r"(?:none|n/a)\b", flags=re.IGNORECASE)
_BLOCKER_ITEM_REF_RUN_RE = re.compile(_ISSUE_REF_RUN, flags=re.IGNORECASE)


def _inside_inline_fence_span(text: str, start: int, end: int) -> bool:
    for m in _INLINE_FENCE_SPAN_RE.finditer(text):
        if m.start(2) <= start and end <= m.end(2):
            return True
    return False


def _line_start_offsets(text: str) -> list[int]:
    offsets = []
    pos = 0
    for line in markdown_fence.split_lines(text, keepends=True):
        offsets.append(pos)
        pos += len(line)
    offsets.append(pos)
    return offsets


def _fenced_block_ranges(text: str) -> list[tuple[int, int]]:
    structure = markdown_fence.scan(text, max_indent=None)
    if not structure.fences:
        return []
    offsets = _line_start_offsets(text)
    ranges: list[tuple[int, int]] = []
    for fence in structure.fences:
        start = offsets[fence.start]
        end = offsets[fence.end] if not fence.closed else offsets[fence.end - 1]
        ranges.append((start, end))
    return ranges


def _inside_fenced_block(text: str, start: int, end: int) -> bool:
    for r_start, r_end in _fenced_block_ranges(text):
        if r_start <= start and end <= r_end:
            return True
    return False


def _strip_fenced_blocks(text: str) -> str:
    out: list[str] = []
    prev = 0
    for start, end in _fenced_block_ranges(text):
        newline = text.find("\n", end)
        out.append(text[prev:start])
        prev = len(text) if newline == -1 else newline + 1
    out.append(text[prev:])
    return "".join(out)


def _is_thematic_break(line: str) -> bool:
    stripped = re.sub(r"[ \t]", "", line.strip())
    return len(stripped) >= 3 and stripped[0] in "-_*" and len(set(stripped)) == 1


def _scan_blocker_sections(text: str) -> tuple[list[int], bool]:
    structure = markdown_fence.scan(text, max_indent=None)
    heading_text_by_line = {heading.line: heading.text for heading in structure.headings}
    refs: list[int] = []
    unreadable = False
    in_section = False
    for index, line in enumerate(markdown_fence.split_lines(text, keepends=True)):
        if structure.is_fenced(index):
            in_section = False
            continue
        heading_text = heading_text_by_line.get(index)
        if heading_text is not None:
            in_section = bool(_BLOCKER_HEADING_TEXT_RE.fullmatch(heading_text.strip()))
            continue
        if not in_section or _is_blockquote_line(line):
            continue
        if _is_thematic_break(line):
            in_section = False
            continue
        item = _LIST_ITEM_RE.match(line)
        candidate = item.group(1).strip() if item is not None else line.strip()
        if not candidate:
            continue
        ref_run = _BLOCKER_ITEM_REF_RUN_RE.match(candidate)
        if ref_run is not None and (item is not None or ref_run.end() == len(candidate)):
            refs.extend(int(m.group(0)[1:]) for m in _ISSUE_REF.finditer(ref_run.group(0)))
            continue
        if _NONE_SENTINEL_RE.match(candidate) or any(
            p.search(candidate) for p in _BLOCKER_PATTERNS
        ):
            continue
        unreadable = True
    return refs, unreadable


def parse_blockers(text: str) -> list[int]:
    if not text:
        return []

    blockers: set[int] = set()
    section_refs, _section_unreadable = _scan_blocker_sections(text)
    blockers.update(section_refs)

    for pattern in _BLOCKER_PATTERNS:
        for match in pattern.finditer(text):
            match_start, match_end = match.start(), match.end()

            if _inside_fenced_block(text, match_start, match_end):
                continue

            line_start = text.rfind("\n", 0, match_start) + 1
            if _is_blockquote_line(text[line_start:match_start]):
                continue

            clause_start, clause_end = _clause_bounds(text, match_start, match_end)
            clause = text[clause_start:clause_end]
            match_rel_start = match_start - clause_start
            match_rel_end = match_end - clause_start

            if _inside_code_span(clause, match_rel_start, match_rel_end):
                continue
            if _inside_quoted_span(clause, match_rel_start, match_rel_end):
                continue

            has_foreign_ref = False
            for ref in _ISSUE_REF.finditer(clause):
                if ref.start() >= match_rel_start and ref.end() <= match_rel_end:
                    continue
                has_foreign_ref = True
                break
            if has_foreign_ref:
                continue

            match_text = match.group(0)
            numbers_in_match = re.findall(r"#(\d+)", match_text)
            for num_str in numbers_in_match:
                try:
                    blockers.add(int(num_str))
                except (ValueError, TypeError):
                    continue

    return sorted(blockers)


def detect_prose_only_dependencies(text: str) -> bool:
    if not text:
        return False

    text = _strip_fenced_blocks(text)

    declared_blockers = set(parse_blockers(text))

    for pattern in _PROSE_DEPENDENCY_PATTERNS:
        for match in pattern.finditer(text):
            if _inside_quoted_prose(text, match.start(), match.end()):
                continue
            return True

    for pattern, negation_sensitive in _ORDERING_ISSUE_REF_PATTERNS:
        for match in pattern.finditer(text):
            if _inside_quoted_prose(text, match.start(), match.end(1)):
                continue
            if negation_sensitive:
                clause_start, _ = _clause_bounds(text, match.start(), match.end(1))
                if _NEGATED_ORDERING_RE.search(text[clause_start : match.start()]):
                    continue
            if _is_noun_merge_match(text, match):
                continue
            refs = {
                int(ref.group(0)[1:]) for ref in _ORDERING_ISSUE_REF_RE.finditer(match.group(0))
            }
            if refs - declared_blockers:
                return True

    _section_refs, section_unreadable = _scan_blocker_sections(text)
    if section_unreadable:
        return True

    return False
