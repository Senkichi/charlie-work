from __future__ import annotations

from dataclasses import dataclass

ROUTES: frozenset[str] = frozenset(
    {"/now", "/history", "/repo", "/issue", "/pr", "/pass", "/flow"}
)


@dataclass(frozen=True)
class View:
    key: str
    name: str
    href: str


VIEWS: tuple[View, ...] = (View("n", "Now", "/now"), View("h", "History", "/history"))


def is_routed(href: str) -> bool:
    if href.startswith("#"):
        return True
    path = href.split("#", 1)[0].split("?", 1)[0]
    return any(path == r or path.startswith(r + "/") for r in ROUTES)


def routed(href: str | None) -> str | None:
    return href if href is not None and is_routed(href) else None


def live_views() -> tuple[View, ...]:
    return tuple(v for v in VIEWS if is_routed(v.href))
