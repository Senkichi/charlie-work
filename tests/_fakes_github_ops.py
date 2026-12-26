"""Scripted answers for named GitHub operations on the shared fake.

Scoped to the operations this series adds, and the seed for any later general
FakeGitHub scripting.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from ci_fleet.github import GitHubError

from charlie_work.github_capabilities._base import GitHubRunResult
from charlie_work.github_capabilities._field_probes import field_list_probes
from charlie_work.github_capabilities.diagnostics import FieldListCheck
from charlie_work.github_capabilities.listings import (
    _normalize_reconcile_issue,
    _normalize_reconcile_pr,
    read_listing_pages,
)
from charlie_work.github_capabilities.transport import RECONCILE_ISSUE_FIELDS, RECONCILE_PR_FIELDS
from charlie_work.github_capabilities.workflow_runs import (
    RunCommand,
    WORKFLOW_RUN_ROW_FIELDS,
)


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

    def _legacy_run(self) -> Callable[..., Any] | None:
        instance_run = self.__dict__.get("run")
        if instance_run is not None:
            return instance_run
        for cls in type(self).__mro__:
            if "run" not in cls.__dict__:
                continue
            if cls.__dict__.get("_named_ops_base_run") is True:
                return None
            return cls.__dict__["run"].__get__(self, type(self))
        return None

    def auth_status(self) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            legacy_run = self._legacy_run()
            if legacy_run is not None:
                try:
                    answer = legacy_run(["auth", "status"])
                except GitHubError as exc:
                    return op_failed(str(exc))
                return op_ok(answer)
            return op_ok("")

        return self.ops.resolve("auth_status", (), {}, default=default)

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
            legacy_run = self._legacy_run()
            if legacy_run is not None:
                answer = legacy_run(
                    [
                        "api",
                        f"repos/{{owner}}/{{repo}}/issues/{issue_number}/dependencies/blocked_by",
                    ],
                    json_output=True,
                    allow_failure=True,
                )
            else:
                answer = getattr(self, "dependencies_response", [])
            if isinstance(answer, GitHubRunResult):
                return answer
            if answer is None:
                return op_failed("no dependencies response")
            return op_ok(answer)

        return self.ops.resolve("issue_blocked_by", (issue_number,), {}, default=default)

    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            legacy_run = self._legacy_run()
            if legacy_run is None:
                return op_failed("unknown")
            answer = legacy_run(
                ["pr", "list", "--head", branch, "--state", "all", "--json", "number"],
                json_output=True,
                allow_failure=True,
            )
            if isinstance(answer, GitHubRunResult):
                return answer
            return op_failed("unknown")

        return self.ops.resolve("pr_numbers_for_head", (branch,), {}, default=default)

    def pr_merge_state(self, pr_number: int) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            legacy_run = self._legacy_run()
            if legacy_run is None:
                return op_failed("unknown")
            answer = legacy_run(
                ["pr", "view", str(pr_number), "--json", "state,mergedAt,headRefOid"],
                json_output=True,
                allow_failure=True,
            )
            if isinstance(answer, GitHubRunResult):
                return answer
            return op_failed("unknown")

        return self.ops.resolve("pr_merge_state", (pr_number,), {}, default=default)

    def issue_state(self, issue_number: int) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            legacy_run = self._legacy_run()
            if legacy_run is None:
                return op_failed("unknown")
            answer = legacy_run(
                ["issue", "view", str(issue_number), "--json", "state"],
                json_output=True,
                allow_failure=True,
            )
            if isinstance(answer, GitHubRunResult):
                return answer
            return op_failed("unknown")

        return self.ops.resolve("issue_state", (issue_number,), {}, default=default)

    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        def default() -> list[dict[str, Any]]:
            legacy_run = self._legacy_run()
            if legacy_run is not None:

                def fetch_page(page: int) -> Any:
                    return legacy_run(
                        [
                            "api",
                            f"repos/{{owner}}/{{repo}}/pulls?state={state}&per_page=100&page={page}",
                        ],
                        json_output=True,
                    )

                rows = read_listing_pages(
                    fetch_page,
                    per_page=100,
                    max_pages=max_pages,
                    route=f"gh api pulls?state={state}",
                )
                return [_normalize_reconcile_pr(row) for row in rows]
            if state == "all":
                return [_normalize_reconcile_pr(row) for row in getattr(self, "prs", [])]
            return []

        return self.ops.resolve(
            "all_pull_requests",
            (),
            {"state": state, "max_pages": max_pages},
            default=default,
        )

    def all_issues(self) -> list[dict[str, Any]]:
        def default() -> list[dict[str, Any]]:
            legacy_run = self._legacy_run()
            if legacy_run is not None:

                def fetch_page(page: int) -> Any:
                    return legacy_run(
                        [
                            "api",
                            f"repos/{{owner}}/{{repo}}/issues?state=all&per_page=100&page={page}",
                        ],
                        json_output=True,
                    )

                rows = read_listing_pages(
                    fetch_page,
                    per_page=100,
                    max_pages=None,
                    route="gh api issues?state=all",
                )
            else:
                rows = getattr(self, "issues", [])
            return [
                _normalize_reconcile_issue(issue)
                for issue in rows
                if isinstance(issue, dict) and not issue.get("pull_request")
            ]

        return self.ops.resolve("all_issues", (), {}, default=default)

    def pr_discussion(
        self,
        pr_number: int,
        surface: Literal["issue_comments", "reviews", "review_comments"] = "issue_comments",
    ) -> list[dict[str, Any]] | None:
        def default() -> list[dict[str, Any]] | None:
            routes = {
                "issue_comments": f"repos/{{owner}}/{{repo}}/issues/{pr_number}/comments",
                "reviews": f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/reviews",
                "review_comments": f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/comments",
            }
            legacy_run = self._legacy_run()
            if legacy_run is not None:
                answer = legacy_run(
                    ["api", "--paginate", routes[surface]],
                    json_output=True,
                    allow_failure=True,
                )
                if isinstance(answer, GitHubRunResult):
                    if not answer.ok or not isinstance(answer.value, list):
                        return None
                    return answer.value
                if isinstance(answer, list):
                    return [item for item in answer if isinstance(item, dict)]
                return None
            if surface == "issue_comments":
                return getattr(self, "pr_external_issue_comments", {}).get(pr_number, [])
            if surface == "reviews":
                return getattr(self, "pr_external_reviews", {}).get(pr_number, [])
            return getattr(self, "pr_external_review_comments", {}).get(pr_number, [])

        return self.ops.resolve(
            "pr_discussion", (pr_number,), {"surface": surface}, default=default
        )

    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult:
        def default() -> GitHubRunResult:
            legacy_run = self._legacy_run()
            if legacy_run is None:
                return op_ok("")
            if command == "rerun":
                argv = ["run", "rerun", str(run_id)]
                verb = "rerun"
            elif command == "rerun_failed":
                argv = ["run", "rerun", str(run_id), "--failed"]
                verb = "rerun"
            elif command == "cancel":
                argv = ["run", "cancel", str(run_id)]
                verb = "cancel"
            else:
                raise ValueError(f"unknown workflow run command: {command!r}")
            answer = legacy_run(argv, allow_failure=True)
            if isinstance(answer, GitHubRunResult):
                return answer
            if isinstance(answer, str):
                return op_ok(answer)
            return op_failed(f"unexpected result from gh run {verb} {run_id}: {answer!r}")

        return self.ops.resolve(
            "workflow_run_command",
            (run_id, command),
            {},
            default=default,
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
            answer: Any = None
            legacy_run = self._legacy_run()
            if legacy_run is not None:
                argv = ["run", "list", "--workflow", workflow, "--branch", branch]
                if status is not None:
                    argv.extend(["--status", status])
                if event is not None:
                    argv.extend(["--event", event])
                argv.extend(["--limit", str(limit), "--json", WORKFLOW_RUN_ROW_FIELDS])
                answer = legacy_run(argv, json_output=True, allow_failure=True)
                if isinstance(answer, list) and not answer and hasattr(self, "runs_response"):
                    answer = getattr(self, "runs_response")
            else:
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
        def default() -> dict[str, Any] | None:
            answer: Any = None
            legacy_run = self._legacy_run()
            if legacy_run is not None:
                answer = legacy_run(
                    ["api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}"],
                    json_output=True,
                    allow_failure=True,
                )
            if isinstance(answer, GitHubRunResult):
                return answer.value if answer.ok and isinstance(answer.value, dict) else None
            return answer if isinstance(answer, dict) else None

        return self.ops.resolve("workflow_run", (run_id,), {}, default=default)

    def actions_job_log(self, job_id: int) -> str | None:
        def default() -> str | None:
            answer: Any = None
            legacy_run = self._legacy_run()
            if legacy_run is not None:
                answer = legacy_run(
                    ["api", f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs"],
                    allow_failure=True,
                )
            else:
                return getattr(self, "job_logs", {}).get(job_id)
            if isinstance(answer, GitHubRunResult):
                return answer.value if answer.ok and isinstance(answer.value, str) else None
            return answer if isinstance(answer, str) else None

        return self.ops.resolve("actions_job_log", (job_id,), {}, default=default)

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
