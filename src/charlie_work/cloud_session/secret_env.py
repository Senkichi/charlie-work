from __future__ import annotations

from collections.abc import MutableMapping


def take_variable(environ: MutableMapping[str, str], name: str) -> str:
    wanted = name.strip().upper()
    if not wanted:
        return ""
    spellings = [key for key in environ if key.strip().upper() == wanted]
    exact = name if name in spellings else (spellings[0] if spellings else None)
    value = environ[exact] if exact is not None else ""
    for key in spellings:
        del environ[key]
    return value
