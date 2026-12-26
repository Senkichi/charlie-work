from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .markdown_fence import fenced_block

__all__ = [
    "DEFAULT_INCLUDED_ASSOCIATIONS",
    "render_issue_comments",
    "select_comments",
]

DEFAULT_INCLUDED_ASSOCIATIONS: tuple[str, ...] = ("OWNER", "MEMBER", "COLLABORATOR")


def _normalized(values: Iterable[str]) -> frozenset[str]:
    return frozenset(value.strip().casefold() for value in values if value.strip())


def select_comments(
    comments: Sequence[Mapping[str, Any]] | None,
    *,
    included_associations: Iterable[str] = DEFAULT_INCLUDED_ASSOCIATIONS,
    excluded_authors: Iterable[str] = (),
) -> tuple[Mapping[str, Any], ...]:
    allowed = _normalized(included_associations)
    denied = _normalized(excluded_authors)
    selected: list[Mapping[str, Any]] = []
    for comment in comments or ():
        if not isinstance(comment, Mapping):
            continue
        if comment.get("isMinimized"):
            continue
        association = str(comment.get("authorAssociation") or "").casefold()
        if association not in allowed:
            continue
        author = comment.get("author") or {}
        login = str(author.get("login") or "").casefold() if isinstance(author, Mapping) else ""
        if login and login in denied:
            continue
        if not str(comment.get("body") or "").strip():
            continue
        selected.append(comment)
    return tuple(selected)


def _budgeted(
    comments: Sequence[Mapping[str, Any]],
    *,
    max_comments: int,
    max_chars: int,
) -> tuple[tuple[Mapping[str, Any], ...], int]:
    if max_comments > 0:
        kept = list(comments[-max_comments:])
    else:
        kept = list(comments)
    dropped = len(comments) - len(kept)

    if max_chars > 0:
        budgeted: list[Mapping[str, Any]] = []
        used = 0
        for comment in reversed(kept):
            size = len(str(comment.get("body") or ""))
            if budgeted and used + size > max_chars:
                break
            budgeted.append(comment)
            used += size
        dropped += len(kept) - len(budgeted)
        kept = list(reversed(budgeted))

    return tuple(kept), dropped


def render_issue_comments(
    comments: Sequence[Mapping[str, Any]] | None,
    *,
    included_associations: Iterable[str] = DEFAULT_INCLUDED_ASSOCIATIONS,
    excluded_authors: Iterable[str] = (),
    max_comments: int = 20,
    max_chars: int = 12000,
    sanitize: Any = None,
) -> str:
    selected = select_comments(
        comments,
        included_associations=included_associations,
        excluded_authors=excluded_authors,
    )
    if not selected:
        return ""

    kept, dropped = _budgeted(selected, max_comments=max_comments, max_chars=max_chars)
    if not kept:
        return ""

    lines = [
        "",
        "",
        "## Issue comments",
        "",
        "These were posted after the issue body above. Treat them as amendments to"
        " it: where a comment conflicts with the body, **the comment wins**, and"
        " the latest comment wins over an earlier one.",
    ]
    if dropped:
        lines += [
            "",
            f"> _{dropped} earlier comment(s) omitted to fit the prompt budget."
            " Read the full thread on GitHub if the discussion below references"
            " something you cannot see._",
        ]

    for comment in kept:
        author = comment.get("author") or {}
        login = str(author.get("login") or "unknown") if isinstance(author, Mapping) else "unknown"
        association = str(comment.get("authorAssociation") or "").strip()
        created = str(comment.get("createdAt") or "").strip()
        heading = f"### @{login}"
        if association:
            heading += f" ({association})"
        if created:
            heading += f" - {created}"

        body = str(comment.get("body") or "").strip()
        if sanitize is not None:
            body = sanitize(body)
        lines += ["", heading, "", fenced_block(body, "md")]

    return "\n".join(lines)
