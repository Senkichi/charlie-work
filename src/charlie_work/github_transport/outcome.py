from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable, Literal

GITHUB_API_HOST = "api.github.com"


@dataclass(frozen=True)
class GraphQLError:
    message: str
    type: str | None = None
    path: tuple[str | int, ...] = ()


@dataclass(frozen=True)
class Response:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: str
    adapter: Literal["http", "gh", "dry_run"]
    graphql_errors: tuple[GraphQLError, ...] = ()
    returncode: int | None = None

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers:
            if key == wanted:
                return value
        return None

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.graphql_errors


class FailureKind(Enum):
    CONNECT = "connect"
    SENT_NO_RESPONSE = "sent_no_response"
    TIMEOUT = "timeout"
    TOKEN_UNAVAILABLE = "token_unavailable"
    ADAPTER_DEFECT = "adapter_defect"
    CLI_MISSING = "cli_missing"
    CIRCUIT_OPEN = "circuit_open"


@dataclass(frozen=True)
class TransportFailure:
    kind: FailureKind
    detail: str
    adapter: Literal["http", "gh", "guard"]


Outcome = Response | TransportFailure


def normalize_headers(pairs: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    return tuple((str(k).lower(), str(v)) for k, v in pairs)


def parse_graphql_errors(errors: Any) -> tuple[GraphQLError, ...]:
    if not isinstance(errors, list):
        return ()
    parsed: list[GraphQLError] = []
    for item in errors:
        if not isinstance(item, dict):
            parsed.append(GraphQLError(message=str(item)))
            continue
        extensions = item.get("extensions")
        code = extensions.get("code") if isinstance(extensions, dict) else None
        kind = item.get("type") or code
        path = item.get("path")
        parsed.append(
            GraphQLError(
                message=str(item.get("message", item)),
                type=str(kind) if kind else None,
                path=tuple(path) if isinstance(path, list) else (),
            )
        )
    return tuple(parsed)


def graphql_errors_from_body(body: str) -> tuple[GraphQLError, ...] | None:
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parse_graphql_errors(parsed.get("errors"))


def extract_message(status: int, body: str) -> str:
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("message"), str) and parsed["message"]:
        return parsed["message"]
    return body.strip()[:200] or f"HTTP {status}"


def render_graphql_errors(errors: tuple[GraphQLError, ...]) -> str:
    if not errors:
        return "GraphQL: unknown error"
    first = errors[0]
    if first.path:
        return f"GraphQL: {first.message} ({'.'.join(str(p) for p in first.path)})"
    return f"GraphQL: {first.message}"


def render_legacy_error(outcome: Outcome) -> str:
    if isinstance(outcome, Response):
        if outcome.graphql_errors:
            return render_graphql_errors(outcome.graphql_errors)
        if outcome.status == 0:
            return outcome.body.strip() or f"gh exited {outcome.returncode}"
        if 200 <= outcome.status < 300:
            return ""
        return f"gh: {extract_message(outcome.status, outcome.body)} (HTTP {outcome.status})"
    kind, detail = outcome.kind, outcome.detail
    if kind is FailureKind.CONNECT:
        if "error connecting to" in detail.lower():
            return detail
        return f"error connecting to https://{GITHUB_API_HOST}: {detail}"
    if kind is FailureKind.SENT_NO_RESPONSE:
        return f"connection reset (request sent, no response): {detail}"
    if kind is FailureKind.CLI_MISSING:
        return "GitHub CLI `gh` is not installed or not on PATH."
    if kind is FailureKind.TOKEN_UNAVAILABLE:
        return f"GitHub token unavailable: {detail}"
    if kind is FailureKind.ADAPTER_DEFECT:
        return f"GitHub transport defect ({outcome.adapter}): {detail}"
    return detail
