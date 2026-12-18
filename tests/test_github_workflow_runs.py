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
