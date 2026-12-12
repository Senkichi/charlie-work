"""Scripted answers for named GitHub operations on the shared fake.

Scoped to the operations this series adds, and the seed for any later general
FakeGitHub scripting.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from charlie_work.github_capabilities._base import GitHubRunResult


class OpScript:
    def __init__(self) -> None:
        self._answers: dict[str, list[Any]] = {}
        self._calls: dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]] = {}

    def answer(self, op: str, *answers: Any) -> None:
        self._answers.setdefault(op, []).extend(answers)

    def calls_to(self, op: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return list(self._calls.get(op, []))

    def resolve(
        self,
        op: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        default: Callable[[], Any],
    ) -> Any:
        self._calls.setdefault(op, []).append((args, dict(kwargs)))
        answers = self._answers.get(op, [])
        if not answers:
            return default()
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class ScriptedCiFleetClient:
    def __init__(self, script: OpScript) -> None:
        self._script = script

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
    ) -> Any:
        return self._script.resolve(
            "ci_fleet_client.run",
            (list(args),),
            {"json_output": json_output, "allow_failure": allow_failure},
            default=lambda: [] if json_output else "",
        )


class NamedOpsFake:
    def ci_fleet_client(self) -> ScriptedCiFleetClient:
        return ScriptedCiFleetClient(self.ops)

    @property
    def ops(self) -> OpScript:
        script = self.__dict__.get("_named_ops")
        if script is None:
            script = OpScript()
            self.__dict__["_named_ops"] = script
        return script


def op_ok(value: Any = "") -> GitHubRunResult:
    return GitHubRunResult(
        ok=True,
        returncode=0,
        stdout=value if isinstance(value, str) else "",
        stderr="",
        value=value,
        error=None,
    )


def op_failed(error: str) -> GitHubRunResult:
    return GitHubRunResult(
        ok=False,
        returncode=1,
        stdout="",
        stderr=error,
        value=None,
        error=error,
    )
