from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from charlie_work.github_capabilities._base import GitHubRunResult
from charlie_work.github_capabilities._field_probes import field_list_probes
from charlie_work.github_capabilities.diagnostics import FieldListCheck
from charlie_work.github_capabilities.listings import (
    _normalize_reconcile_issue,
    _normalize_reconcile_pr,
)
from charlie_work.github_capabilities.transport import RECONCILE_ISSUE_FIELDS, RECONCILE_PR_FIELDS
from charlie_work.github_capabilities.workflow_runs import RunCommand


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

    def auth_status(self) -> GitHubRunResult:
        return self.ops.resolve("auth_status", (), {}, default=lambda: op_ok(""))

    def field_list_report(self) -> tuple[FieldListCheck, ...]:
        def default() -> tuple[FieldListCheck, ...]:
            probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)
            return tuple(
                FieldListCheck(constant, len(fields.split(",")))
                for constant, fields, _probe in probes
            )

        return self.ops.resolve("field_list_report", (), {}, default=default)

    def issue_blocked_by(self, issue_number: int) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            answer = getattr(self, "dependencies_response", [])
            if isinstance(answer, GitHubRunResult):
                return answer
            if answer is None:
                return op_failed("no dependencies response")
            return op_ok(answer)

        return self.ops.resolve("issue_blocked_by", (issue_number,), {}, default=default)

    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult:
        return self.ops.resolve(
            "pr_numbers_for_head", (branch,), {}, default=lambda: op_failed("unknown")
        )

    def pr_merge_state(self, pr_number: int) -> GitHubRunResult:
        return self.ops.resolve(
            "pr_merge_state", (pr_number,), {}, default=lambda: op_failed("unknown")
        )

    def issue_state(self, issue_number: int) -> GitHubRunResult:
        return self.ops.resolve(
            "issue_state", (issue_number,), {}, default=lambda: op_failed("unknown")
        )

    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        def default() -> list[dict[str, Any]]:
            if state != "all":
                return []
            return [_normalize_reconcile_pr(row) for row in getattr(self, "prs", [])]

        return self.ops.resolve(
            "all_pull_requests",
            (),
            {"state": state, "max_pages": max_pages},
            default=default,
        )

    def all_issues(self) -> list[dict[str, Any]]:
        def default() -> list[dict[str, Any]]:
            return [
                _normalize_reconcile_issue(issue)
                for issue in getattr(self, "issues", [])
                if isinstance(issue, dict) and not issue.get("pull_request")
            ]

        return self.ops.resolve("all_issues", (), {}, default=default)

    def pr_discussion(
        self,
        pr_number: int,
        surface: Literal["issue_comments", "reviews", "review_comments"] = "issue_comments",
    ) -> list[dict[str, Any]] | None:
        def default() -> list[dict[str, Any]] | None:
            if surface == "issue_comments":
                return getattr(self, "pr_external_issue_comments", {}).get(pr_number, [])
            if surface == "reviews":
                return getattr(self, "pr_external_reviews", {}).get(pr_number, [])
            return getattr(self, "pr_external_review_comments", {}).get(pr_number, [])

        return self.ops.resolve(
            "pr_discussion", (pr_number,), {"surface": surface}, default=default
        )

    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult:
        return self.ops.resolve(
            "workflow_run_command",
            (run_id, command),
            {},
            default=lambda: op_ok(""),
        )

    def workflow_runs_on_branch(
        self,
        workflow: str,
        branch: str,
        *,
        status: str | None = None,
        event: str | None = None,
        limit: int = 100,
    ) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            answer = getattr(self, "runs_response", [])
            if isinstance(answer, GitHubRunResult):
                return answer
            if isinstance(answer, list):
                return op_ok(answer)
            return op_ok([])

        return self.ops.resolve(
            "workflow_runs_on_branch",
            (workflow, branch),
            {"status": status, "event": event, "limit": limit},
            default=default,
        )

    def workflow_run(self, run_id: int) -> dict[str, Any] | None:
        return self.ops.resolve("workflow_run", (run_id,), {}, default=lambda: None)

    def actions_job_log(self, job_id: int) -> str | None:
        return self.ops.resolve(
            "actions_job_log",
            (job_id,),
            {},
            default=lambda: getattr(self, "job_logs", {}).get(job_id),
        )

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
