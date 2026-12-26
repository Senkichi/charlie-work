from __future__ import annotations

import json
from dataclasses import dataclass, replace
from enum import Enum
from functools import lru_cache
from typing import Any, Literal, Mapping
from urllib.parse import urlencode

RestMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
_REST_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

OperationType = Literal["query", "mutation", "subscription"]
_OPERATION_KEYWORDS = frozenset({"query", "mutation", "subscription"})

ACCEPT_JSON = "application/vnd.github+json"
ACCEPT_DIFF = "application/vnd.github.v3.diff"


class CliCommand(Enum):
    AUTH_TOKEN = ("auth", "token")
    AUTH_STATUS = ("auth", "status")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_text(value: Any, *, default: str | None) -> str | None:
    if value is None:
        return default
    if isinstance(value, str):
        return canonical_json(json.loads(value))
    return canonical_json(value)


@dataclass(frozen=True)
class RestRequest:
    method: RestMethod
    route: str
    query: tuple[tuple[str, str], ...] = ()
    body: str | None = None
    accept: str = ACCEPT_JSON
    long_call: bool = False
    follow_redirect: bool = False

    def __post_init__(self) -> None:
        if self.method not in _REST_METHODS:
            raise ValueError(f"unsupported REST method: {self.method!r}")
        if not self.route or "?" in self.route:
            raise ValueError(f"route must be non-empty and carry no query string: {self.route!r}")
        if self.route.startswith("/"):
            object.__setattr__(self, "route", self.route.lstrip("/"))
        if self.body is not None and self.method == "GET":
            raise ValueError("a GET request cannot carry a body")

    @classmethod
    def of(
        cls,
        method: RestMethod,
        route: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Any = None,
        accept: str = ACCEPT_JSON,
        long_call: bool = False,
        follow_redirect: bool = False,
    ) -> "RestRequest":
        pairs = tuple((str(k), str(v)) for k, v in (query or {}).items())
        return cls(
            method,
            route,
            query=pairs,
            body=_canonical_text(body, default=None),
            accept=accept,
            long_call=long_call,
            follow_redirect=follow_redirect,
        )

    @property
    def is_mutation(self) -> bool:
        return self.method != "GET"

    @property
    def needs_repo(self) -> bool:
        return "{owner}" in self.route or "{repo}" in self.route

    def resolve(self, owner: str, repo: str) -> "RestRequest":
        if not owner or not repo or "/" in owner or "/" in repo:
            raise ValueError(f"invalid owner/repo: {owner!r}/{repo!r}")
        route = self.route.replace("{owner}", owner).replace("{repo}", repo)
        return replace(self, route=route)

    def target(self) -> str:
        if not self.query:
            return self.route
        return f"{self.route}?{urlencode(self.query)}"

    def describe(self) -> str:
        return f"{self.method} {self.route}"


@dataclass(frozen=True)
class GraphQLRequest:
    document: str
    variables: str = "{}"
    partial_ok: bool = False
    long_call: bool = False

    def __post_init__(self) -> None:
        _operation_of(self.document)
        variables = json.loads(self.variables)
        if not isinstance(variables, dict):
            raise ValueError("GraphQL variables must be a JSON object")

    @classmethod
    def of(
        cls,
        document: str,
        variables: Mapping[str, Any] | None = None,
        *,
        partial_ok: bool = False,
        long_call: bool = False,
    ) -> "GraphQLRequest":
        text = _canonical_text(dict(variables or {}), default="{}")
        assert text is not None
        return cls(document, text, partial_ok=partial_ok, long_call=long_call)

    @property
    def operation(self) -> OperationType:
        return _operation_of(self.document)

    @property
    def is_mutation(self) -> bool:
        return self.operation != "query"

    def describe(self) -> str:
        return f"graphql {self.operation}"


@dataclass(frozen=True)
class CliRequest:
    command: CliCommand

    @property
    def is_mutation(self) -> bool:
        return False

    def describe(self) -> str:
        return "gh " + " ".join(self.command.value)


Request = RestRequest | GraphQLRequest | CliRequest


def _skip_string(text: str, i: int) -> int:
    if text.startswith('"""', i):
        end = text.find('"""', i + 3)
        while end != -1 and text[end - 1] == "\\":
            end = text.find('"""', end + 1)
        return len(text) if end == -1 else end + 3
    i += 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i + 1
        i += 1
    return len(text)


@lru_cache(maxsize=512)
def _lex_operations(document: str) -> tuple[OperationType, ...]:
    ops: list[OperationType] = []
    depth = 0
    parens = 0
    expect_body = False
    i, n = 0, len(document)
    while i < n:
        ch = document[i]
        if ch in " \t\r\n,\ufeff":
            i += 1
        elif ch == "#":
            while i < n and document[i] not in "\r\n":
                i += 1
        elif ch == '"':
            i = _skip_string(document, i)
        elif ch == "(":
            parens += 1
            i += 1
        elif ch == ")":
            parens = max(0, parens - 1)
            i += 1
        elif ch == "{":
            if depth == 0 and parens == 0:
                if expect_body:
                    expect_body = False
                else:
                    ops.append("query")
            depth += 1
            i += 1
        elif ch == "}":
            depth = max(0, depth - 1)
            i += 1
        elif ch.isalpha() or ch == "_":
            j = i
            while j < n and (document[j].isalnum() or document[j] == "_"):
                j += 1
            word = document[i:j]
            if depth == 0 and parens == 0 and not expect_body:
                if word in _OPERATION_KEYWORDS:
                    ops.append(word)  # type: ignore[arg-type]
                    expect_body = True
                elif word == "fragment":
                    expect_body = True
            i = j
        else:
            i += 1
    return tuple(ops)


def _operation_of(document: str) -> OperationType:
    ops = _lex_operations(document)
    if len(ops) != 1:
        raise ValueError(f"GraphQL document must declare exactly one operation, found {len(ops)}")
    return ops[0]
