from __future__ import annotations

import re

_DOTDOT_FIRST_SEGMENT_RE = re.compile(r"[\\/]*\.{3,}(?:[\\/]|$)")

_RUN_SEPARATOR_CHARS = " \t\r\n,"


def _is_dotdot_shorthand(candidate: str) -> bool:
    return bool(_DOTDOT_FIRST_SEGMENT_RE.match(candidate))


def _backtick_run_anchor_dir(stripped: str, start: int) -> str | None:
    if stripped[start : start + 1] == "`":
        tick = start
    elif stripped[start - 1 : start] == "`":
        tick = start - 1
    else:
        return None
    pos = tick
    while True:
        i = pos - 1
        while i >= 0 and stripped[i] in _RUN_SEPARATOR_CHARS:
            i -= 1
        if i < 0 or stripped[i] != "`":
            return None
        opener = stripped.rfind("`", 0, i)
        if opener < 0:
            return None
        content = re.sub(r":\d+$", "", stripped[opener + 1 : i])
        if not content.startswith(("/", "\\")) and not _is_dotdot_shorthand(content):
            sep = max(content.rfind("/"), content.rfind("\\"))
            if sep > 0:
                return content[:sep]
        pos = opener


def _resolve_list_shorthand(candidate: str, stripped: str, start: int) -> str | None:
    if not candidate.startswith(("/", "\\")):
        return None
    anchor = _backtick_run_anchor_dir(stripped, start)
    if anchor is None:
        return None
    return anchor.rstrip("/\\") + "/" + candidate.lstrip("/\\").replace("\\", "/")
