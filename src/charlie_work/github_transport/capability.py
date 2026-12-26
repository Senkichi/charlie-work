from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from .request import CliRequest, GraphQLRequest, Request, RestRequest

_SCOPE: ContextVar[str | None] = ContextVar("github_capability", default=None)
_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")


def capability_name(owner: object) -> str:
    return _CAMEL.sub("_", type(owner).__name__).lower()


@contextmanager
def capability_scope(name: str) -> Iterator[None]:
    token = _SCOPE.set(name)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current_capability() -> str | None:
    return _SCOPE.get()


def derive_capability(request: Request) -> str:
    if isinstance(request, RestRequest):
        parts = [p for p in request.route.split("/") if p]
        if parts and parts[0] == "repos":
            parts = parts[3:]
        return f"rest.{parts[0] if parts else 'repo'}"
    if isinstance(request, GraphQLRequest):
        return f"graphql.{request.operation}"
    if isinstance(request, CliRequest):
        return "cli." + "_".join(request.command.value)
    return "unknown"


def resolve_capability(request: Request) -> str:
    return current_capability() or derive_capability(request)
