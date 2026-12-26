from __future__ import annotations

import re

_SHA_RE = re.compile(r"\A[0-9a-fA-F]{4,64}\Z")

_REF_FORBIDDEN_CHARS = frozenset("~^:?*[\\")

_REF_WHITESPACE = frozenset(" \t\n\r\f\v")


def _has_control_char(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def require_valid_sha(value: str, *, context: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.match(value):
        raise ValueError(
            f"{context}: {value!r} is not a valid git object SHA (expected 4-64 hex characters)"
        )
    return value


def require_valid_ref_name(value: str, *, context: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{context}: ref name is empty or not a string")
    if value == "@":
        raise ValueError(f"{context}: {value!r} is not a valid git ref name")
    if value.startswith((".", "-", "/")):
        raise ValueError(f"{context}: {value!r} is not a valid git ref name")
    if value.endswith((".", "/")):
        raise ValueError(f"{context}: {value!r} ends with '/' or '.' (not a valid git ref name)")
    if ".." in value:
        raise ValueError(f"{context}: {value!r} contains '..' (not a valid git ref name)")
    if "@{" in value:
        raise ValueError(f"{context}: {value!r} contains '@{{' (not a valid git ref name)")
    if _has_control_char(value):
        raise ValueError(f"{context}: {value!r} is not a valid git ref name")
    if any(c in _REF_FORBIDDEN_CHARS or c in _REF_WHITESPACE for c in value):
        raise ValueError(f"{context}: {value!r} is not a valid git ref name")
    for part in value.split("/"):
        if not part:
            raise ValueError(f"{context}: {value!r} is not a valid git ref name")
        if part.startswith("."):
            raise ValueError(f"{context}: {value!r} is not a valid git ref name")
        if part.endswith(".lock"):
            raise ValueError(f"{context}: {value!r} is not a valid git ref name")
    return value


def require_valid_rev(value: str, *, context: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{context}: revision is empty or not a string")
    if _SHA_RE.match(value):
        return value
    return require_valid_ref_name(value, context=context)


__all__ = ["require_valid_ref_name", "require_valid_rev", "require_valid_sha"]
