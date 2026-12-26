from __future__ import annotations

import re

from .config import LAUNCHER_OWNED_DIRS

_EXT = r"\.[a-zA-Z][a-zA-Z0-9]{0,9}"

_REL_PATH = rf"(?<![\w/.])((?:[\w.-]+/)+[\w.-]+{_EXT})(?![\w])"

_ABS_WIN_PATH = rf"(?<![\w])([A-Za-z]:[\\/](?:[\w.-]+[\\/])+[\w.-]+{_EXT})(?![\w])"
_ABS_POSIX_PATH = rf"(?<![\w])(/(?:[\w.-]+/)+[\w.-]+{_EXT})(?![\w])"

_TICK_PATH = rf"`([^`]*(?:/|\\)[^`]*{_EXT})`"

_PATH_RE = re.compile(
    "|".join((_TICK_PATH, _ABS_WIN_PATH, _ABS_POSIX_PATH, _REL_PATH)),
)

_PLACEHOLDER_SEGMENT = re.compile(r"^(?:[A-Za-z]+-N|.*[<>].*)$")

_EMBEDDED_WHITESPACE_RE = re.compile(r"\s")

_GLOB_METACHAR = re.compile(r"[*?\[\]]")


def _has_placeholder_segment(candidate: str) -> bool:
    return any(_PLACEHOLDER_SEGMENT.match(seg) for seg in re.split(r"[\\/]+", candidate))


def _is_launcher_owned_path(candidate: str) -> bool:
    segments = re.split(r"[\\/]+", candidate, maxsplit=1)
    return bool(segments) and segments[0] in LAUNCHER_OWNED_DIRS


def _is_dropped_candidate(candidate: str) -> bool:
    return (
        _has_placeholder_segment(candidate)
        or _GLOB_METACHAR.search(candidate) is not None
        or _is_launcher_owned_path(candidate)
    )


def _split_whitespace_candidate(raw: str) -> list[str]:
    path_shaped = 0
    pieces: list[str] = []
    for span in re.finditer(r"\S+", raw):
        for sub in _PATH_RE.finditer(span.group(0)):
            piece = next((g for g in sub.groups() if g is not None), "")
            if not piece:
                continue
            path_shaped += 1
            if _is_dropped_candidate(piece):
                continue
            pieces.append(piece)
    if path_shaped < 2:
        return []
    return pieces
