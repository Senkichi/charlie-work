from __future__ import annotations

import re
from collections.abc import Iterable

_SAFE = re.compile(r"[A-Za-z0-9_./:+=-]+")

_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"


def ps_quote(arg: str) -> str:
    if _SAFE.fullmatch(arg):
        return arg
    return "'" + "".join(c * 2 if c in _SINGLE_QUOTES else c for c in arg) + "'"


def join_command(args: Iterable[str]) -> str:
    return " ".join(ps_quote(a) for a in args)
