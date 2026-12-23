from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GH_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class _MarkdownStructure:
    fenced_line_spans: tuple[tuple[int, int], ...]
    quoted_lines: frozenset[int]
    heading_lines: tuple[int, ...]


_MD_LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")

_MD_FENCE_DELIM_RE = re.compile(r"^(`{3,}|~{3,})[ \t]*(.*)$")
_MD_BLOCKQUOTE_RE = re.compile(r"^>")
_MD_ATX_HEADING_RE = re.compile(r"^#{1,6}([ \t].*)?$")


def _md_split_lines(text: str, *, keepends: bool = False) -> list[str]:
    if not text:
        return []
    lines: list[str] = []
    pos = 0
    for match in _MD_LINE_ENDING_RE.finditer(text):
        end = match.end() if keepends else match.start()
        lines.append(text[pos:end])
        pos = match.end()
    if pos < len(text):
        lines.append(text[pos:])
    return lines


def _md_strip_marker_indent(line: str, max_indent: int | None = 3) -> str | None:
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
        if max_indent is not None and columns > max_indent:
            break
    if max_indent is not None and columns > max_indent:
        return None
    return line[chars:]


def _md_find_fence_close(
    lines: list[str], start: int, char: str, length: int, max_indent: int | None = 3
) -> int | None:
    close_re = re.compile(rf"^{re.escape(char)}{{{length},}}[ \t]*$")
    for index in range(start, len(lines)):
        stripped = _md_strip_marker_indent(lines[index], max_indent)
        if stripped is not None and close_re.match(stripped):
            return index
    return None


def _scan_markdown_structure(text: str, *, max_indent: int | None = 3) -> _MarkdownStructure:
    lines = _md_split_lines(text)
    fenced_spans: list[tuple[int, int]] = []
    quoted: set[int] = set()
    heading_lines: list[int] = []

    line_count = len(lines)
    index = 0
    while index < line_count:
        stripped = _md_strip_marker_indent(lines[index])
        container_stripped = _md_strip_marker_indent(lines[index], max_indent)

        if container_stripped is not None:
            delimiter = _MD_FENCE_DELIM_RE.match(container_stripped)
            if delimiter is not None:
                run, info = delimiter.group(1), delimiter.group(2).strip()
                char, length = run[0], len(run)
                if char == "`" and "`" in info:
                    index += 1
                    continue
                close_at = _md_find_fence_close(lines, index + 1, char, length, max_indent)
                end = close_at + 1 if close_at is not None else line_count
                fenced_spans.append((index, end))
                index = end
                continue

            if _MD_BLOCKQUOTE_RE.match(container_stripped):
                quoted.add(index)
                index += 1
                continue

        if stripped is not None:
            if _MD_ATX_HEADING_RE.match(stripped):
                heading_lines.append(index)
                index += 1
                continue

        index += 1

    return _MarkdownStructure(
        fenced_line_spans=tuple(fenced_spans),
        quoted_lines=frozenset(quoted),
        heading_lines=tuple(heading_lines),
    )


_INLINE_TRIPLE_SPAN_RE = re.compile(r"(`{3,}).+?\1", re.DOTALL)


def _strip_fenced_code_blocks(text: str) -> str:
    structure = _scan_markdown_structure(text, max_indent=None)
    if structure.fenced_line_spans:
        lines = _md_split_lines(text, keepends=True)
        drop = [False] * len(lines)
        for start, end in structure.fenced_line_spans:
            for index in range(start, min(end, len(lines))):
                drop[index] = True
        text = "".join(line for line, is_dropped in zip(lines, drop) if not is_dropped)
    return _INLINE_TRIPLE_SPAN_RE.sub("", text)


_ISSUE_REF_RE = re.compile(r"#(\d+)\b")
_BRANCH_ISSUE_NUMBER_RE = re.compile(r"^[A-Za-z][\w.]*/(\d+)(?=[-_/]|$)")
_NEGATION_WORDS = ("not", "never", "without", "cannot")
_NEGATION_CONTRACTION_SUFFIX = "n't"
_NEGATION_RE = re.compile(
    r"\b(?:" + "|".join(_NEGATION_WORDS) + r")\b|" + re.escape(_NEGATION_CONTRACTION_SUFFIX),
    flags=re.IGNORECASE,
)
_NEGATION_LOOKBEHIND_CHARS = 32
_QUOTE_CHARS = "\"'`"
_QUOTE_LOOKAROUND_CHARS = 40


def _has_preceding_negation(text: str, match_start: int) -> bool:
    window_start = max(0, match_start - _NEGATION_LOOKBEHIND_CHARS)
    return bool(_NEGATION_RE.search(text, window_start, match_start))


def _is_quoted(text: str, match_start: int, match_end: int) -> bool:
    line_start = text.rfind("\n", 0, match_start) + 1
    line_end = text.find("\n", match_end)
    if line_end == -1:
        line_end = len(text)
    before = text[max(line_start, match_start - _QUOTE_LOOKAROUND_CHARS) : match_start]
    after = text[match_end : min(line_end, match_end + _QUOTE_LOOKAROUND_CHARS)]
    return any(q in before and q in after for q in _QUOTE_CHARS)


def _mentioned_issue_numbers(text: str) -> set[int]:
    return {number for number, _non_closing in issue_mention_occurrences(text)}


def _branch_issue_number(branch: str) -> int | None:
    match = _BRANCH_ISSUE_NUMBER_RE.match(branch)
    return int(match.group(1)) if match else None


_NON_CLOSING_KEYWORDS_RE = re.compile(
    r"\b(?:refs?|references?|related|see|follow[-\s]?up|defer(?:red|ral|s)?"
    r"|part\s+of|filed\s+as)\b",
    flags=re.IGNORECASE,
)

_NON_CLOSING_CLAUSE_BOUNDARIES = frozenset(".;!?()—–")

_OUT_OF_SCOPE_MARKERS_RE = re.compile(
    r"\b(?:out[-\s]of[-\s]scope|not[-\s]in[-\s]scope|deferred[-\s]to|follow[-\s]?up|left[-\s]for)\b",
    flags=re.IGNORECASE,
)
_SENTENCE_END_RE = re.compile(r"[.!?]\s")


def _is_non_closing_context(text: str, match_start: int) -> bool:
    line_start = text.rfind("\n", 0, match_start) + 1
    prefix = text[line_start:match_start]
    boundary = max(prefix.rfind(c) for c in _NON_CLOSING_CLAUSE_BOUNDARIES)
    clause = prefix[boundary + 1 :]
    if _NON_CLOSING_KEYWORDS_RE.search(clause):
        return True
    return bool(_OUT_OF_SCOPE_MARKERS_RE.search(_sentence_prefix(prefix)))


def _sentence_prefix(prefix: str) -> str:
    ends = [m.end() for m in _SENTENCE_END_RE.finditer(prefix)]
    return prefix[ends[-1] :] if ends else prefix


def issue_mention_occurrences(text: str) -> list[tuple[int, bool]]:
    stripped = _strip_fenced_code_blocks(text)
    occurrences: list[tuple[int, bool]] = []
    for match in _ISSUE_REF_RE.finditer(stripped):
        if _has_preceding_negation(stripped, match.start()):
            continue
        if _is_quoted(stripped, match.start(), match.end()):
            continue
        occurrences.append((int(match.group(1)), _is_non_closing_context(stripped, match.start())))
    return occurrences


STALE_MENTION_PARKED_LABELS_DEFAULT: frozenset[str] = frozenset(
    {
        "blocked",
        "needs-design",
        "human-action",
        "question",
        "wontfix",
        "duplicate",
        "invalid",
        "tracker",
        "umbrella",
        "epic",
    }
)


def parked_label_names(heartbeat_section: Any) -> frozenset[str]:
    if not isinstance(heartbeat_section, dict):
        return STALE_MENTION_PARKED_LABELS_DEFAULT
    configured = heartbeat_section.get("stale_mention_parked_labels")
    if configured is None:
        return STALE_MENTION_PARKED_LABELS_DEFAULT
    if isinstance(configured, str):
        configured = (configured,)
    try:
        return frozenset(str(name) for name in configured)
    except TypeError:
        return STALE_MENTION_PARKED_LABELS_DEFAULT


BOT_AUTHOR_LOGINS: frozenset[str] = frozenset({"dependabot", "renovate"})


def pr_author_is_bot(author: Any) -> bool:
    if isinstance(author, dict):
        if author.get("is_bot") is True or str(author.get("type") or "").lower() == "bot":
            return True
        login = str(author.get("login") or "")
    elif isinstance(author, str):
        login = author
    else:
        return False
    return login.endswith("[bot]") or login.lower() in BOT_AUTHOR_LOGINS


def lifecycle_label_names(labels_section: Any) -> frozenset[str]:
    if not isinstance(labels_section, dict):
        return frozenset()
    return frozenset(
        value
        for key, value in labels_section.items()
        if key != "ready" and isinstance(value, str) and value
    )


def mention_exempt_by_label(names: set[str], managed: frozenset[str]) -> bool:
    return bool(names & managed) or any(name.startswith("agent:") for name in names)


_GIT_LOG_RECORD_SEP = "\x1e"
_GIT_LOG_FIELD_SEP = "\x1f"


def get_merged_commit_messages(
    repo_root: Path, limit: int
) -> tuple[bool, list[tuple[str, str]], str]:
    try:
        proc = subprocess.run(
            [
                "git",
                "log",
                f"-n{limit}",
                f"--pretty=format:%h{_GIT_LOG_FIELD_SEP}%B{_GIT_LOG_RECORD_SEP}",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [], f"git log failed to run: {exc}"
    if proc.returncode != 0:
        stderr = proc.stderr.strip().replace("\n", " ")[:200]
        return False, [], f"git log exited {proc.returncode}: {stderr}"

    commits: list[tuple[str, str]] = []
    for record in proc.stdout.split(_GIT_LOG_RECORD_SEP):
        record = record.strip("\n")
        if not record:
            continue
        sha, _, message = record.partition(_GIT_LOG_FIELD_SEP)
        commits.append((sha, message))
    return True, commits, ""
