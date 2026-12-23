from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "MIN_FENCE_LENGTH",
    "fence_for",
    "fenced_block",
    "FenceSpan",
    "Heading",
    "MarkdownStructure",
    "fence_bodies_latest_first",
    "strip_fenced_blocks",
    "scan",
    "is_blockquote_marker",
    "split_lines",
    "restore_message_boundaries",
]

MIN_FENCE_LENGTH = 3

_BACKTICK_RUN_RE = re.compile(r"`+")


def fence_for(text: str) -> str:
    longest = max((len(run) for run in _BACKTICK_RUN_RE.findall(text)), default=0)
    return "`" * max(MIN_FENCE_LENGTH, longest + 1)


def fenced_block(text: str, info: str = "") -> str:
    fence = fence_for(text)
    return f"{fence}{info}\n{text}\n{fence}"


_LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")

_FENCE_DELIM_RE = re.compile(r"^(`{3,}|~{3,})[ \t]*(.*)$")

_BLOCKQUOTE_RE = re.compile(r"^>")

_ATX_HEADING_RE = re.compile(r"^(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")

_ATX_CLOSING_RUN_RE = re.compile(r"(?:^|[ \t])#+$")


def split_lines(text: str, *, keepends: bool = False) -> list[str]:
    if not text:
        return []
    lines: list[str] = []
    pos = 0
    for match in _LINE_ENDING_RE.finditer(text):
        end = match.end() if keepends else match.start()
        lines.append(text[pos:end])
        pos = match.end()
    if pos < len(text):
        lines.append(text[pos:])
    return lines


def _leading_indent_columns(line: str, limit: int | None = 3) -> tuple[int, int]:
    columns = 0
    chars = 0
    for char in line:
        if char == " ":
            columns += 1
        elif char == "\t":
            columns += 4 - (columns % 4)
        else:
            break
        chars += 1
        if limit is not None and columns > limit:
            break
    return columns, chars


def _strip_marker_indent(line: str, max_indent: int | None = 3) -> str | None:
    columns, chars = _leading_indent_columns(line, max_indent)
    if max_indent is not None and columns > max_indent:
        return None
    return line[chars:]


@dataclass(frozen=True)
class FenceSpan:
    start: int
    end: int
    char: str
    length: int
    info: str
    closed: bool

    def __contains__(self, line: int) -> bool:
        return self.start <= line < self.end


@dataclass(frozen=True)
class Heading:
    line: int
    level: int
    text: str


@dataclass(frozen=True)
class MarkdownStructure:
    line_count: int
    fences: tuple[FenceSpan, ...]
    quoted_lines: frozenset[int]
    headings: tuple[Heading, ...]

    @property
    def fenced_line_spans(self) -> tuple[tuple[int, int], ...]:
        return tuple((fence.start, fence.end) for fence in self.fences)

    @property
    def heading_lines(self) -> tuple[int, ...]:
        return tuple(heading.line for heading in self.headings)

    def is_fenced(self, line: int) -> bool:
        return any(line in fence for fence in self.fences)


def is_blockquote_marker(line: str, *, max_indent: int | None = 3) -> bool:
    stripped = _strip_marker_indent(line, max_indent)
    return stripped is not None and _BLOCKQUOTE_RE.match(stripped) is not None


def _find_fence_close(
    lines: list[str],
    start: int,
    char: str,
    length: int,
    max_indent: int | None = 3,
) -> int | None:
    close_re = re.compile(rf"^{re.escape(char)}{{{length},}}[ \t]*$")
    for index in range(start, len(lines)):
        stripped = _strip_marker_indent(lines[index], max_indent)
        if stripped is not None and close_re.match(stripped):
            return index
    return None


def _strip_atx_closing_run(text: str) -> str:
    text = text.rstrip(" \t")
    match = _ATX_CLOSING_RUN_RE.search(text)
    if match:
        text = text[: match.start()].rstrip(" \t")
    return text


def scan(text: str, *, max_indent: int | None = 3) -> MarkdownStructure:
    lines = split_lines(text)
    fences: list[FenceSpan] = []
    quoted: set[int] = set()
    headings: list[Heading] = []

    line_count = len(lines)
    index = 0
    while index < line_count:
        stripped = _strip_marker_indent(lines[index])
        container_stripped = _strip_marker_indent(lines[index], max_indent)

        if container_stripped is not None:
            delimiter = _FENCE_DELIM_RE.match(container_stripped)
            if delimiter is not None:
                run, info = delimiter.group(1), delimiter.group(2).strip()
                char, length = run[0], len(run)
                if char == "`" and "`" in info:
                    # region to skip. The very next line is scanned fresh,
                    index += 1
                    continue
                close_at = _find_fence_close(lines, index + 1, char, length, max_indent)
                end = close_at + 1 if close_at is not None else line_count
                fences.append(
                    FenceSpan(
                        start=index,
                        end=end,
                        char=char,
                        length=length,
                        info=info,
                        closed=close_at is not None,
                    )
                )
                index = end
                continue

            if _BLOCKQUOTE_RE.match(container_stripped):
                quoted.add(index)
                index += 1
                continue

        if stripped is not None:
            heading_match = _ATX_HEADING_RE.match(stripped)
            if heading_match is not None:
                level = len(heading_match.group(1))
                text_group = heading_match.group(2) or ""
                headings.append(
                    Heading(line=index, level=level, text=_strip_atx_closing_run(text_group))
                )
                index += 1
                continue

        index += 1

    return MarkdownStructure(
        line_count=line_count,
        fences=tuple(fences),
        quoted_lines=frozenset(quoted),
        headings=tuple(headings),
    )


def fence_bodies_latest_first(text: str) -> list[str]:
    lines = split_lines(text)
    bodies: list[str] = []
    for fence in scan(text).fences:
        content_end = fence.end - 1 if fence.closed else fence.end
        bodies.append("\n".join(lines[fence.start + 1 : content_end]))
    bodies.reverse()
    return bodies


def strip_fenced_blocks(text: str) -> str:
    structure = scan(text)
    if not structure.fences:
        return text
    lines = split_lines(text, keepends=True)
    drop = [False] * len(lines)
    for fence in structure.fences:
        end = fence.end if fence.closed else len(lines)
        for index in range(fence.start, end):
            drop[index] = True
    return "".join(line for line, is_dropped in zip(lines, drop) if not is_dropped)


_GLUED_FENCE_OPENER_RE = re.compile(r"(?<=[^\n])(?=```[A-Za-z0-9_+-]+[ \t]*\n)")


def restore_message_boundaries(log_text: str) -> str:
    return _GLUED_FENCE_OPENER_RE.sub("\n", log_text)
