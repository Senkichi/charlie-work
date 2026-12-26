from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Union

from . import Result

KEY_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]*"

BLOCKED_BY_PATTERN = rf"^(?:key:{KEY_PATTERN}|#[0-9]+)$"

_KIND_PATTERN = r"decision|permission|report"

TURN_OUTPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Foreman turn output",
    "type": "object",
    "additionalProperties": False,
    "required": ["turn_summary", "actions"],
    "properties": {
        "turn_summary": {"type": "string", "minLength": 1},
        "actions": {"type": "array", "items": {"$ref": "#/$defs/action"}},
    },
    "$defs": {
        "action": {
            "type": "object",
            "required": ["type"],
            "oneOf": [
                {"$ref": "#/$defs/file_issue"},
                {"$ref": "#/$defs/amend_issue"},
                {"$ref": "#/$defs/withdraw_issue"},
                {"$ref": "#/$defs/comment_issue"},
                {"$ref": "#/$defs/raise_item"},
                {"$ref": "#/$defs/write_memory"},
                {"$ref": "#/$defs/delete_memory"},
                {"$ref": "#/$defs/propose_done"},
            ],
        },
        "file_issue": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "key", "repo", "title", "body"],
            "properties": {
                "type": {"const": "file_issue"},
                "key": {"type": "string", "pattern": f"^{KEY_PATTERN}$"},
                "repo": {"type": "string", "minLength": 1},
                "title": {"type": "string", "minLength": 1},
                "body": {"type": "string"},
                "blocked_by": {
                    "type": "array",
                    "items": {"type": "string", "pattern": BLOCKED_BY_PATTERN},
                },
            },
        },
        "amend_issue": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "repo", "number", "body"],
            "properties": {
                "type": {"const": "amend_issue"},
                "repo": {"type": "string", "minLength": 1},
                "number": {"type": "integer", "minimum": 1},
                "body": {"type": "string"},
            },
        },
        "withdraw_issue": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "repo", "number", "reason"],
            "properties": {
                "type": {"const": "withdraw_issue"},
                "repo": {"type": "string", "minLength": 1},
                "number": {"type": "integer", "minimum": 1},
                "reason": {"type": "string", "minLength": 1},
            },
        },
        "comment_issue": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "repo", "number", "body"],
            "properties": {
                "type": {"const": "comment_issue"},
                "repo": {"type": "string", "minLength": 1},
                "number": {"type": "integer", "minimum": 1},
                "body": {"type": "string", "minLength": 1},
            },
        },
        "raise_item": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "key", "kind", "question"],
            "properties": {
                "type": {"const": "raise_item"},
                "key": {"type": "string", "pattern": f"^{KEY_PATTERN}$"},
                "kind": {"type": "string", "enum": ["decision", "permission", "report"]},
                "question": {"type": "string", "minLength": 1},
                "options": {"type": "array", "items": {"type": "string", "minLength": 1}},
                "recommended": {"type": "integer", "minimum": 0},
                "command": {"type": "string", "minLength": 1},
            },
        },
        "write_memory": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "path", "content"],
            "properties": {
                "type": {"const": "write_memory"},
                "path": {"type": "string", "minLength": 1},
                "content": {"type": "string"},
            },
        },
        "delete_memory": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "path"],
            "properties": {
                "type": {"const": "delete_memory"},
                "path": {"type": "string", "minLength": 1},
            },
        },
        "propose_done": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "evidence"],
            "properties": {
                "type": {"const": "propose_done"},
                "evidence": {"type": "string", "minLength": 1},
            },
        },
    },
}


@dataclass(frozen=True)
class FileIssueAction:
    type: ClassVar[str] = "file_issue"
    key: str
    repo: str
    title: str
    body: str
    blocked_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class AmendIssueAction:
    type: ClassVar[str] = "amend_issue"
    repo: str
    number: int
    body: str


@dataclass(frozen=True)
class WithdrawIssueAction:
    type: ClassVar[str] = "withdraw_issue"
    repo: str
    number: int
    reason: str


@dataclass(frozen=True)
class CommentIssueAction:
    type: ClassVar[str] = "comment_issue"
    repo: str
    number: int
    body: str


@dataclass(frozen=True)
class RaiseItemAction:
    type: ClassVar[str] = "raise_item"
    key: str
    kind: str
    question: str
    options: tuple[str, ...] = ()
    recommended: int | None = None
    command: str | None = None


@dataclass(frozen=True)
class WriteMemoryAction:
    type: ClassVar[str] = "write_memory"
    path: str
    content: str


@dataclass(frozen=True)
class DeleteMemoryAction:
    type: ClassVar[str] = "delete_memory"
    path: str


@dataclass(frozen=True)
class ProposeDoneAction:
    type: ClassVar[str] = "propose_done"
    evidence: str


Action = Union[
    FileIssueAction,
    AmendIssueAction,
    WithdrawIssueAction,
    CommentIssueAction,
    RaiseItemAction,
    WriteMemoryAction,
    DeleteMemoryAction,
    ProposeDoneAction,
]

ACTION_TYPES: frozenset[str] = frozenset(
    {
        FileIssueAction.type,
        AmendIssueAction.type,
        WithdrawIssueAction.type,
        CommentIssueAction.type,
        RaiseItemAction.type,
        WriteMemoryAction.type,
        DeleteMemoryAction.type,
        ProposeDoneAction.type,
    }
)


@dataclass(frozen=True)
class TurnOutput:
    turn_summary: str
    actions: tuple[Action, ...]


_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any] | None:
    match = re.fullmatch(r"#/\$defs/([A-Za-z0-9_-]+)", ref)
    if not match:
        return None
    target = root.get("$defs", {}).get(match.group(1))
    return target if isinstance(target, dict) else None


def _validate(instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str) -> list[str]:
    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = _resolve_ref(ref, root)
        if target is None:
            return [f"{path}: unsupported $ref {ref!r} in the turn output schema"]
        return _validate(instance, target, root, path)

    problems: list[str] = []

    expected_type = schema.get("type")
    if expected_type is not None:
        names = [expected_type] if isinstance(expected_type, str) else list(expected_type)
        if not any(_TYPE_CHECKS[name](instance) for name in names):
            return [f"{path}: expected type {expected_type!r}"]

    if "const" in schema and instance != schema["const"]:
        problems.append(f"{path}: must be {schema['const']!r}")
        return problems

    if "enum" in schema and instance not in schema["enum"]:
        problems.append(f"{path}: must be one of {schema['enum']!r}")
        return problems

    if isinstance(instance, dict):
        for name in schema.get("required", []):
            if name not in instance:
                problems.append(f"{path}.{name}: required property missing")
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                problems.extend(_validate(value, properties[key], root, f"{path}.{key}"))
            elif additional is False:
                problems.append(f"{path}.{key}: additional property not allowed")
            elif isinstance(additional, dict):
                problems.extend(_validate(value, additional, root, f"{path}.{key}"))

    if isinstance(instance, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, value in enumerate(instance):
                problems.extend(_validate(value, items, root, f"{path}[{i}]"))
        if "minItems" in schema and len(instance) < schema["minItems"]:
            problems.append(f"{path}: at least {schema['minItems']} item(s) required")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            problems.append(f"{path}: at most {schema['maxItems']} item(s) allowed")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            problems.append(f"{path}: at least {schema['minLength']} character(s) required")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            problems.append(f"{path}: at most {schema['maxLength']} character(s) allowed")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            problems.append(f"{path}: must match pattern {schema['pattern']!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            problems.append(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            problems.append(f"{path}: must be <= {schema['maximum']}")

    for i, sub in enumerate(schema.get("allOf", [])):
        problems.extend(_validate(instance, sub, root, path))

    any_of = schema.get("anyOf")
    if any_of is not None:
        if not any(not _validate(instance, sub, root, path) for sub in any_of):
            problems.append(f"{path}: must match at least one allowed shape")

    one_of = schema.get("oneOf")
    if one_of is not None:
        branch_problems = [_validate(instance, sub, root, path) for sub in one_of]
        clean = [i for i, ps in enumerate(branch_problems) if not ps]
        if len(clean) > 1:
            problems.append(f"{path}: matches more than one allowed action shape")
        elif not clean:
            chosen: list[str] | None = None
            discriminator = instance.get("type") if isinstance(instance, dict) else None
            matching = [
                i
                for i, sub in enumerate(one_of)
                if isinstance(sub, dict)
                and _branch_type_const(sub, root) == discriminator
                and discriminator is not None
            ]
            if len(matching) == 1:
                chosen = branch_problems[matching[0]]
            problems.extend(chosen or [f"{path}: does not match any allowed action shape"])

    return problems


def _branch_type_const(subschema: dict[str, Any], root: dict[str, Any]) -> Any:
    target = subschema
    ref = subschema.get("$ref")
    if isinstance(ref, str):
        target = _resolve_ref(ref, root) or {}
    properties = target.get("properties", {})
    type_schema = properties.get("type", {})
    return type_schema.get("const")


def validate_turn_output(document: Any) -> tuple[str, ...]:
    return tuple(_validate(document, TURN_OUTPUT_SCHEMA, TURN_OUTPUT_SCHEMA, "$"))


_BUILDERS = {
    "file_issue": lambda a: FileIssueAction(
        key=a["key"],
        repo=a["repo"],
        title=a["title"],
        body=a["body"],
        blocked_by=tuple(a.get("blocked_by", ())),
    ),
    "amend_issue": lambda a: AmendIssueAction(repo=a["repo"], number=a["number"], body=a["body"]),
    "withdraw_issue": lambda a: WithdrawIssueAction(
        repo=a["repo"], number=a["number"], reason=a["reason"]
    ),
    "comment_issue": lambda a: CommentIssueAction(
        repo=a["repo"], number=a["number"], body=a["body"]
    ),
    "raise_item": lambda a: RaiseItemAction(
        key=a["key"],
        kind=a["kind"],
        question=a["question"],
        options=tuple(a.get("options", ())),
        recommended=a.get("recommended"),
        command=a.get("command"),
    ),
    "write_memory": lambda a: WriteMemoryAction(path=a["path"], content=a["content"]),
    "delete_memory": lambda a: DeleteMemoryAction(path=a["path"]),
    "propose_done": lambda a: ProposeDoneAction(evidence=a["evidence"]),
}


def parse_turn_output(document: Any) -> Result[TurnOutput]:
    problems = validate_turn_output(document)
    if problems:
        return Result(error="turn output failed schema: " + "; ".join(problems))
    actions = tuple(_BUILDERS[a["type"]](a) for a in document["actions"])
    return Result(value=TurnOutput(turn_summary=document["turn_summary"], actions=actions))


def load_turn_output(path: Path) -> Result[TurnOutput]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Result(error=f"{path.name}: not found at {path}")
    except OSError as exc:
        return Result(error=f"{path.name}: unreadable: {exc}")
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        return Result(error=f"{path.name}: invalid JSON: {exc}")
    return parse_turn_output(document)
