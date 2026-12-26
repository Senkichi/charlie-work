from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any


@dataclass(frozen=True)
class MergePathPorts:
    load_state_locked: Callable[..., dict[str, Any]]
    load_state: Callable[..., dict[str, Any]]
    state_lock: Callable[..., Any]
    linked_issue_number: Callable[..., Any]
    detect_cross_pr_revert: Callable[..., Any]
    utc_now: Callable[..., str]
    command_result: Callable[..., Any]


_WORKFLOW_ATTRS: dict[str, str] = {
    "load_state_locked": "load_state_locked",
    "load_state": "load_state",
    "state_lock": "state_lock",
    "linked_issue_number": "linked_issue_number",
    "detect_cross_pr_revert": "detect_cross_pr_revert",
    "utc_now": "utc_now",
}

_LEAF_ATTRS: dict[str, tuple[str, str]] = {
    "command_result": ("charlie_work.command_result", "CommandResult"),
}


def _late_bound(attr: str, module: str = "charlie_work.workflow") -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        import importlib

        return getattr(importlib.import_module(module), attr)(*args, **kwargs)

    call.__name__ = attr
    return call


def ports_from_workflow() -> MergePathPorts:
    bound = {name: _late_bound(attr) for name, attr in _WORKFLOW_ATTRS.items()}
    bound.update({name: _late_bound(attr, module) for name, (module, attr) in _LEAF_ATTRS.items()})
    return MergePathPorts(**bound)


assert {f.name for f in fields(MergePathPorts)} == set(_WORKFLOW_ATTRS) | set(_LEAF_ATTRS)
