"""Take a secret out of a process environment so no child process inherits it.

A leaf module, like ``billing``: no network or subprocess imports.
"""

from __future__ import annotations

from collections.abc import MutableMapping


def take_variable(environ: MutableMapping[str, str], name: str) -> str:
    """Remove the variable ``name`` names from ``environ`` and return its value.

    The name matches ignoring case and surrounding whitespace, as
    ``billing.is_billing_variable`` does, so every spelling a child could
    resolve to the variable goes. When several spellings are present the exact
    one supplies the value. A blank ``name`` or an unset variable gives ``""``
    and leaves ``environ`` as it was.
    """
    wanted = name.strip().upper()
    if not wanted:
        return ""
    spellings = [key for key in environ if key.strip().upper() == wanted]
    exact = name if name in spellings else (spellings[0] if spellings else None)
    value = environ[exact] if exact is not None else ""
    for key in spellings:
        del environ[key]
    return value
