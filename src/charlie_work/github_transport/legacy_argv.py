from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl

from .request import ACCEPT_JSON, CliCommand, CliRequest, Request, RestRequest

if TYPE_CHECKING:
    from .json_read import JsonRead

_REDIRECT_PATH_SUFFIXES = ("/logs",)


@dataclass(frozen=True)
class Translated:
    request: "Request | JsonRead"
    paginate: bool = False


def _split_route(path: str) -> tuple[str, list[tuple[str, str]]]:
    route, _, query = path.partition("?")
    return route, parse_qsl(query, keep_blank_values=True)


def _rest_row(args: list[str], long_call: bool) -> Translated | None:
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


_STATES = frozenset({"open", "closed", "merged", "all"})


def _flag_values(
    args: list[str], start: int, allowed: frozenset[str]
) -> dict[str, list[str]] | None:
    found: dict[str, list[str]] = {}
    i = start
    while i < len(args):
        flag = args[i]
        if flag not in allowed or i + 1 >= len(args):
            return None
        found.setdefault(flag, []).append(args[i + 1])
        i += 2
    return found


def _single(values: dict[str, list[str]], flag: str) -> str | None:
    seen = values.get(flag)
    return seen[-1] if seen else None


def _limit(values: dict[str, list[str]], default: int) -> int | None:
    raw = _single(values, "--limit")
    if raw is None:
        return default
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _json_row(args: list[str], long_call: bool) -> Translated | None:
    from .json_read import JsonRead

    if len(args) < 4 or args[0] not in ("issue", "pr") or args[-2] != "--json":
        return None
    resource, verb, fields = args[0], args[1], args[-1]
    body = args[:-2]
    if verb in ("view", "checks") and len(body) == 3 and body[2].isdigit():
        if verb == "checks" and resource != "pr":
            return None
        return Translated(
            JsonRead(resource, verb, fields, number=int(body[2]), long_call=long_call)  # type: ignore[arg-type]
        )
    if verb != "list":
        return None
    values = _flag_values(
        body, 2, frozenset({"--state", "--limit", "--label", "--head", "--search"})
    )
    if values is None:
        return None
    limit = _limit(values, 30)
    state = _single(values, "--state") or "open"
    if limit is None or state not in _STATES:
        return None
    head, search = _single(values, "--head"), _single(values, "--search")
    labels = tuple(values.get("--label", ()))
    if len(labels) > 1:
        return None
    if search is not None:
        if resource != "pr" or head is not None or labels:
            return None
        return Translated(
            JsonRead(
                "pr",
                "search",
                fields,
                state=state,
                search=search,
                limit=limit,
                long_call=long_call,
            )
        )
    if head is not None and resource != "pr" or labels and resource != "issue":
        return None
    return Translated(
        JsonRead(
            resource,  # type: ignore[arg-type]
            "list",
            fields,
            state=state,
            labels=labels,
            head=head,
            limit=limit,
            long_call=long_call,
        )
    )


_CLI_ROWS = {command.value: command for command in CliCommand}


def request_for_argv(args: list[str], *, long_call: bool = False) -> Translated | None:
    if tuple(args) in _CLI_ROWS:
        return Translated(CliRequest(_CLI_ROWS[tuple(args)]))
    if args and args[0] in ("issue", "pr"):
        return _json_row(args, long_call)
    if not args or args[0] != "api":
        return None
    return _rest_row(args, long_call)


__all__ = [
    "Translated",
    "request_for_argv",
]
