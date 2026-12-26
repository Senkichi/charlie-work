from __future__ import annotations

import functools
from importlib import resources
from importlib.resources.abc import Traversable
from types import MappingProxyType
from typing import Mapping

from charlie_work.dashboard.theme.theme import generate_css

_STATIC = "static"


def static_dir_traversable() -> Traversable:
    return resources.files(__package__).joinpath(_STATIC)


def _walk(node: Traversable, prefix: str) -> dict[str, Traversable]:
    found: dict[str, Traversable] = {}
    for child in node.iterdir():
        rel = f"{prefix}{child.name}"
        if child.is_dir():
            found.update(_walk(child, rel + "/"))
        elif child.is_file():
            found[rel] = child
    return found


@functools.cache
def _asset_index() -> Mapping[str, Traversable]:
    return MappingProxyType(_walk(static_dir_traversable(), ""))


def static_asset(relpath: str) -> Traversable:
    if (
        not relpath
        or any(c in relpath for c in ("\\", ":", "%", "\x00"))
        or relpath.startswith("/")
        or any(p in ("", ".", "..") for p in relpath.split("/"))
    ):
        raise ValueError(f"invalid static path: {relpath!r}")
    try:
        return _asset_index()[relpath]
    except KeyError:
        raise FileNotFoundError(relpath) from None


def base_css() -> str:
    return static_asset("base.css").read_text(encoding="utf-8")


def stylesheet() -> str:
    return generate_css() + "\n" + base_css()
