from __future__ import annotations

import re

REDACTED = "<redacted>"

_WELL_FORMED = re.compile(r"[\x21-\x7e]+")
_AUTH_VALUE = re.compile(r"(?i)\b(?:bearer\s+\S+|token\s+[A-Za-z0-9_.\-=]{20,})")
_TOKEN_SHAPES = re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})")


def is_well_formed(token: str) -> bool:
    return _WELL_FORMED.fullmatch(token) is not None


def _spellings(secret: str) -> list[str]:
    forms = {secret, repr(secret)[1:-1], ascii(secret)[1:-1]}
    forms.add(repr(secret.encode("utf-8", errors="replace"))[2:-1])
    return sorted((f for f in forms if f), key=len, reverse=True)


def redact(text: str, *secrets: str | None) -> str:
    for secret in secrets:
        if not secret:
            continue
        for form in _spellings(secret):
            text = text.replace(form, REDACTED)
    text = _AUTH_VALUE.sub(f"Bearer {REDACTED}", text)
    return _TOKEN_SHAPES.sub(REDACTED, text)
