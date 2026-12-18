"""Contract tests for the WorkflowRuns capability."""

from __future__ import annotations

from pathlib import Path

import pytest
from _fake_transport import FakeAdapter, make_github, ok, sent
from _fakes_github import FakeGitHub
from _fakes_github_ops import op_failed

from charlie_work.github import GitHubError
from charlie_work.github_transport.capability import current_capability
from charlie_work.github_transport.outcome import Outcome
from charlie_work.github_transport.request import Request
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_no_remote import no_remote_result
from charlie_work.workflow import _is_rerun_already_running_error


def _capability_script(script: list[Outcome]) -> tuple[FakeAdapter, list[str | None]]:
    capabilities: list[str | None] = []
    served = 0

    def handler(request: Request) -> Outcome:
        nonlocal served
        capabilities.append(current_capability())
        answer = script[min(served, len(script) - 1)]
        served += 1
        return answer

    return FakeAdapter("http", handler=handler), capabilities


def test_shim_serves_run_list_over_rest(tmp_path: Path) -> None:
    """A workflow name is resolved, then its own runs route is read with the filters."""
    workflows = {
        "workflows": [{"id": 5, "name": "CI", "state": "active"}, {"id": 6, "name": "Other"}]
    }
    runs = {"workflow_runs": [
        {
            "id": 1,
            "name": "CI",
            "status": "queued",
            "created_at": "t1",
            "head_branch": "main",
            "head_sha": "abc123",
        },
    ]}  # fmt: skip
    http, capabilities = _capability_script([ok(workflows), ok(runs)])
    github, _, _ = make_github(tmp_path, http=http)

    result = github.workflow_runs_on_branch("CI", "main", status="queued", limit=100)

    assert result.ok is True
    assert result.value == [
        {
            "databaseId": 1,
            "status": "queued",
            "createdAt": "t1",
            "headBranch": "main",
            "headSha": "abc123",
        }
    ]
    lookup, request = http.api_requests
    assert lookup.route == "repos/octo/hello/actions/workflows"
    assert request.route == "repos/octo/hello/actions/workflows/5/runs"
    assert dict(request.query) == {
        "per_page": "100",
        "exclude_pull_requests": "true",
        "branch": "main",
        "status": "queued",
    }
    assert capabilities == ["workflow_runs", "workflow_runs"]


@pytest.mark.parametrize("failure_kind", ["request", "slug"], ids=["request", "unresolvable-slug"])
def test_workflow_runs_on_branch_failure_is_a_value(tmp_path: Path, failure_kind: str) -> None:
    github, http, gh_adapter = make_github(
        tmp_path,
        http=FakeAdapter("http", [ok({"message": "Not Found"}, status=404)]),
    )
    if failure_kind == "slug":

        def unresolvable() -> tuple[str, str]:
            raise GitHubError("no remote")

        object.__setattr__(github, "_repo_owner_name", unresolvable)

    result = github.workflow_runs_on_branch("CI", "main", status="queued", limit=100)

    assert result.ok is False
    if failure_kind == "slug":
        assert http.calls == []
        assert gh_adapter.calls == []


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (ok({"id": 7, "status": "queued"}), {"id": 7, "status": "queued"}),
        (ok({"message": "Not Found"}, status=404), None),
    ],
    ids=["dict", "missing"],
)
def test_workflow_run_read(tmp_path: Path, reply: Outcome, expected: dict | None) -> None:
    http, capabilities = _capability_script([reply])
    github, _, _ = make_github(tmp_path, http=http)

    assert github.workflow_run(7) == expected
    assert sent(http) == [("GET", "repos/{owner}/{repo}/actions/runs/7", None)]
    assert capabilities == ["workflow_runs"]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (ok("line1\nline2\n"), "line1\nline2"),
        (ok({"message": "Not Found"}, status=404), None),
    ],
    ids=["text", "missing"],
)
def test_actions_job_log_read(tmp_path: Path, reply: Outcome, expected: str | None) -> None:
    http, capabilities = _capability_script([reply])
    github, _, _ = make_github(tmp_path, http=http)

    assert github.actions_job_log(9) == expected
    assert sent(http) == [("GET", "repos/{owner}/{repo}/actions/jobs/9/logs", None)]
    assert http.api_requests[0].follow_redirect is True
    assert capabilities == ["workflow_runs"]


@pytest.mark.parametrize("status", [200, 404], ids=["dict", "missing"])
def test_self_hosted_runners_read(tmp_path: Path, status: int) -> None:
    payload = {"total_count": 1, "runners": [{"busy": False}]}
    reply = ok(payload, status=status)
    http, capabilities = _capability_script([reply])
    github, _, _ = make_github(tmp_path, http=http)

    if status == 200:
        assert github.self_hosted_runners() == payload
    else:
        with pytest.raises(GitHubError):
            github.self_hosted_runners()
    assert sent(http) == [("GET", "repos/{owner}/{repo}/actions/runners", None)]
    assert capabilities == ["workflow_runs"]


def test_fake_workflow_run_reads_answer_from_fake_state() -> None:
    fake = FakeGitHub()
    row = {
        "databaseId": 1,
        "status": "queued",
        "createdAt": "t1",
        "headBranch": "main",
        "headSha": "abc123",
    }
    fake.runs_response = [row]
    fake.job_logs[9] = "log text"

    result = fake.workflow_runs_on_branch("CI", "main", status="queued", limit=100)

    assert result.ok is True
    assert result.value == [row]
    assert fake.workflow_run(7) is None
    assert fake.actions_job_log(9) == "log text"
    assert fake.actions_job_log(10) is None


def test_fake_workflow_run_reads_replay_a_run_override() -> None:
    row = {"databaseId": 1, "status": "queued"}
    replayed: list[tuple[list[str], bool, bool]] = []

    class ReplayFake(FakeGitHub):
        def run(self, args, *, json_output=False, allow_failure=False):  # noqa: ANN001, ANN202
            replayed.append((list(args), json_output, allow_failure))
            joined = " ".join(args)
            if "run" in args and "list" in args:
                return [row]
            if "/actions/runs/" in joined:
                return {"status": "queued"}
            if "/actions/jobs/" in joined:
                return "override log"
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake = ReplayFake()

    assert fake.workflow_runs_on_branch("CI", "main", status="queued", limit=100).value == [row]
    assert fake.workflow_run(7) == {"status": "queued"}
    assert fake.actions_job_log(9) == "override log"
    assert replayed == [
        (
            [
                "run",
                "list",
                "--workflow",
                "CI",
                "--branch",
                "main",
                "--status",
                "queued",
                "--limit",
                "100",
                "--json",
                "databaseId,status,createdAt,headBranch,headSha",
            ],
            True,
            True,
        ),
        (["api", "repos/{owner}/{repo}/actions/runs/7"], True, True),
        (["api", "repos/{owner}/{repo}/actions/jobs/9/logs"], False, True),
    ]


@pytest.mark.parametrize(
    ("command", "suffix"),
    [
        ("rerun", "rerun"),
        ("rerun_failed", "rerun-failed-jobs"),
        ("cancel", "cancel"),
    ],
    ids=["rerun", "rerun_failed", "cancel"],
)
def test_workflow_run_command_posts_each_command(
    tmp_path: Path, command: str, suffix: str
) -> None:
    github, http, _gh_adapter = make_github(
        tmp_path, http=FakeAdapter("http", [ok({}, status=201)])
    )

    result = github.workflow_run_command(7, command)  # type: ignore[arg-type]

    assert result.ok is True
    assert sent(http) == [("POST", f"repos/{{owner}}/{{repo}}/actions/runs/7/{suffix}", None)]


def test_workflow_run_command_returns_a_refusal_as_a_value(tmp_path: Path) -> None:
    github, _http, _gh_adapter = make_github(
        tmp_path,
        http=FakeAdapter(
            "http",
            [ok({"message": "Cannot rerun a workflow that is already running"}, status=403)],
        ),
    )

    result = github.workflow_run_command(7, "rerun")

    assert result.ok is False
    assert _is_rerun_already_running_error(result.error or "")


def test_workflow_run_command_dry_run_is_an_ok_result_without_a_request(tmp_path: Path) -> None:
    github, http, gh_adapter = make_github(tmp_path, dry_run=True)

    result = github.workflow_run_command(7, "cancel")

    assert result.ok is True
    assert http.api_requests == []
    assert gh_adapter.api_requests == []


def test_workflow_run_command_rejects_an_unknown_command(tmp_path: Path) -> None:
    github, http, gh_adapter = make_github(tmp_path)

    with pytest.raises(ValueError):
        github.workflow_run_command(7, "delete")  # type: ignore[arg-type]

    assert http.calls == []
    assert gh_adapter.calls == []


def test_workflow_run_command_books_the_workflow_runs_label(tmp_path: Path) -> None:
    capabilities: list[str | None] = []

    def handler(request: Request) -> Outcome:
        capabilities.append(current_capability())
        return ok({}, status=201)

    github, http, _gh_adapter = make_github(tmp_path, http=FakeAdapter("http", handler=handler))

    assert github.workflow_run_command(7, "rerun").ok is True
    assert len(http.api_requests) == 1
    assert capabilities == ["workflow_runs"]


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "cancel", "7"],
        ["run", "rerun", "7"],
        ["run", "rerun", "7", "--failed"],
    ],
    ids=["cancel", "rerun", "rerun_failed"],
)
def test_github_run_refuses_the_retired_run_argv(tmp_path: Path, argv: list[str]) -> None:
    github, http, gh_adapter = make_github(tmp_path)

    with pytest.raises(GitHubError, match="unsupported argv"):
        github.run(argv, allow_failure=True)

    assert http.calls == []
    assert gh_adapter.calls == []


def test_fake_workflow_run_command_replays_a_run_override() -> None:
    class CancelledFake(FakeGitHub):
        def run(self, args, *, json_output=False, allow_failure=False):  # noqa: ANN001, ANN202
            if args == ["run", "cancel", "5"]:
                return "Cancelled"
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    assert CancelledFake().workflow_run_command(5, "cancel").ok is True

    class NoneFake(FakeGitHub):
        def run(self, args, *, json_output=False, allow_failure=False):  # noqa: ANN001, ANN202
            if args == ["run", "cancel", "5"]:
                return None
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    none_result = NoneFake().workflow_run_command(5, "cancel")
    assert none_result.ok is False
    assert none_result.error == "unexpected result from gh run cancel 5: None"

    scripted = CancelledFake()
    scripted.ops.answer("workflow_run_command", op_failed("x"))
    scripted_result = scripted.workflow_run_command(5, "cancel")
    assert scripted_result.ok is False
    assert scripted_result.error == "x"


def test_local_file_github_workflow_run_command_has_no_remote(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")

    assert local.workflow_run_command(7, "cancel") == no_remote_result()
