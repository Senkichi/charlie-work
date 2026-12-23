from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SlugMentionFinding:
    path: str
    line_number: int
    slug: str
    content: str


@dataclass(frozen=True)
class SlugMentionDelta:
    added: list[SlugMentionFinding]
    removed: list[SlugMentionFinding]

    @property
    def net_new(self) -> int:
        return len(self.added) - len(self.removed)


def _slug_patterns(slugs: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    return [(slug, re.compile(r"\b" + re.escape(slug) + r"\b")) for slug in slugs]


def _line_mentions_slug(content: str, patterns: list[tuple[str, re.Pattern[str]]]) -> str | None:
    for slug, pattern in patterns:
        if pattern.search(content):
            return slug
    return None


def find_slug_mentions_in_diff(
    diff_text: str,
    slugs: list[str],
    *,
    exclude_paths: frozenset[str] | None = None,
) -> SlugMentionDelta:
    patterns = _slug_patterns(slugs)
    added: list[SlugMentionFinding] = []
    removed: list[SlugMentionFinding] = []
    new_path = ""
    old_path = ""
    new_line_number = 0
    old_line_number = 0

    for line in diff_text.splitlines():
        if line.startswith("--- "):
            rest = line[4:]
            if rest == "/dev/null":
                old_path = ""
            elif rest.startswith("a/"):
                old_path = rest[2:]
            else:
                old_path = rest
            continue

        if line.startswith("+++ "):
            rest = line[4:]
            if rest == "/dev/null":
                new_path = ""
            elif rest.startswith("b/"):
                new_path = rest[2:]
            else:
                new_path = rest
            continue

        if line.startswith("@@"):
            new_line_number = _parse_new_start(line)
            old_line_number = _parse_old_start(line)
            continue

        if line.startswith("+"):
            if new_path and not _excluded(new_path, exclude_paths):
                content = line[1:]
                line_no = new_line_number
                slug = _line_mentions_slug(content, patterns)
                if slug is not None:
                    added.append(
                        SlugMentionFinding(
                            path=new_path,
                            line_number=line_no,
                            slug=slug,
                            content=content,
                        )
                    )
            new_line_number += 1
            continue

        if line.startswith("-"):
            if old_path and not _excluded(old_path, exclude_paths):
                content = line[1:]
                line_no = old_line_number
                slug = _line_mentions_slug(content, patterns)
                if slug is not None:
                    removed.append(
                        SlugMentionFinding(
                            path=old_path,
                            line_number=line_no,
                            slug=slug,
                            content=content,
                        )
                    )
            old_line_number += 1
            continue

        if line.startswith(" "):
            new_line_number += 1
            old_line_number += 1

    return SlugMentionDelta(added=added, removed=removed)


def _excluded(path: str, exclude_paths: frozenset[str] | None) -> bool:
    if exclude_paths is None:
        return False
    for entry in exclude_paths:
        if entry.endswith("/"):
            if path.startswith(entry):
                return True
        elif path == entry:
            return True
    return False


def count_slug_mentions_in_text(text: str, slugs: list[str]) -> int:
    patterns = _slug_patterns(slugs)
    count = 0
    for line in text.splitlines():
        if _line_mentions_slug(line, patterns) is not None:
            count += 1
    return count


def _parse_new_start(hunk_header: str) -> int:
    plus_idx = hunk_header.find("+", 3)
    if plus_idx == -1:
        return 0
    rest = hunk_header[plus_idx + 1 :]
    num_str = ""
    for ch in rest:
        if ch.isdigit():
            num_str += ch
        else:
            break
    return int(num_str) if num_str else 0


def _parse_old_start(hunk_header: str) -> int:
    minus_idx = hunk_header.find("-", 3)
    if minus_idx == -1:
        return 0
    rest = hunk_header[minus_idx + 1 :]
    num_str = ""
    for ch in rest:
        if ch.isdigit():
            num_str += ch
        else:
            break
    return int(num_str) if num_str else 0
