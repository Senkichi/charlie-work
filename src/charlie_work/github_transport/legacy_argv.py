"""The legacy ``GitHub.run(argv)`` edge (ADR-0006, design section 0 item 3).

``GitHubLike.run(argv)`` stays because ``FakeGitHub`` is unchanged and a
handful of callers outside the capability layer still pass gh argv. This
module is the closed, test-pinned table that maps those argv shapes onto
requests. It is an edge adapter for old callers, not the contract: the table
only shrinks (``tests/test_github_transport_legacy_argv.py`` pins the row
count).

Every argv maps to exactly one of:

* a ``RestRequest`` for the ``gh api`` REST-GET shape,
* ``None``: not in the table. ``GitHub.run`` raises ``GitHubError`` for it;
  there is no verbatim ``gh`` passthrough.

Each row fails closed: any flag, second positional or header the row does not
model is ``None``, so a mutating ``gh api`` spelling (``-X POST``, ``-f``,
``--input``) can never reach the transport through ``run``. Mutation-ness of
a translated request comes from its method or operation.

This module imports only ``request``; the transport package sits below the
capability layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl

from .request import ACCEPT_JSON, Request, RestRequest

if TYPE_CHECKING:  # json_read imports the guard, which imports this module
    from .json_read import JsonRead

# Endpoint path suffix whose request follows a redirect: the Actions job-log
# endpoint answers 302 to a signed URL with a raw-text body (gt-design G3).
_REDIRECT_PATH_SUFFIXES = ("/logs",)


# ---------------------------------------------------------------------------
# the request values
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Translated:
    """One table lookup: the request to send and whether to follow pages."""

    request: "Request | JsonRead"
    paginate: bool = False


def _split_route(path: str) -> tuple[str, list[tuple[str, str]]]:
    route, _, query = path.partition("?")
    return route, parse_qsl(query, keep_blank_values=True)


def _rest_row(args: list[str], long_call: bool) -> Translated | None:
    """`gh api [--paginate] [-H Accept: X] PATH`: the REST-GET row.

    Fails closed: any other flag, a second positional, or a header other than
    ``Accept`` is not in the table.
    """
    path: str | None = None
    accept = ACCEPT_JSON
    paginate = False
    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--paginate":
            paginate = True
            i += 1
            continue
        if arg == "-H":
            if i + 1 >= len(args):
                return None
            header_text = args[i + 1]
            i += 2
        elif arg.startswith("-H") and len(arg) > 2:
            header_text = arg[2:]
            i += 1
        elif arg.startswith("-"):
            return None
        else:
            if path is not None:
                return None
            path = arg
            i += 1
            continue
        name, sep, value = header_text.partition(":")
        if not sep or name.strip().lower() != "accept":
            return None
        accept = value.strip()
    if path is None:
        return None
    route, query = _split_route(path)
    follow = route.endswith(_REDIRECT_PATH_SUFFIXES)
    try:
        request = RestRequest(
            "GET",
            route,
            query=tuple(query),
            accept=accept,
            long_call=long_call,
            follow_redirect=follow,
        )
    except ValueError:
        return None
    return Translated(request, paginate=paginate)


def request_for_argv(args: list[str], *, long_call: bool = False) -> Translated | None:
    """Map gh argv (without the leading ``gh``) onto a request, or ``None``
    when the argv is not in the table."""
    if not args or args[0] != "api":
        return None
    return _rest_row(args, long_call)


__all__ = [
    "Translated",
    "request_for_argv",
]
