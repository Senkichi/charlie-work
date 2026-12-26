from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _fake_transport import FakeAdapter, graphql_failure, make_github, ok, token_ok
from _fakes_github import FakeGitHub
from _fakes_github_ops import op_failed, op_ok

from charlie_work import doctor
from charlie_work.config import OrchestratorConfig
from charlie_work.doctor import run_doctor
from charlie_work.github import (
    GitHub,
    GitHubError,
    RECONCILE_ISSUE_FIELDS,
    RECONCILE_PR_FIELDS,
)
from charlie_work.github_capabilities._field_list_stamp import STAMP_FILENAME
from charlie_work.github_capabilities._field_probes import field_list_probes
from charlie_work.github_capabilities._outcome import raise_for_failure
from charlie_work.github_transport import (
    Adapters,
    CliCommand,
    CliRequest,
    GraphQLRequest,
    Response,
    RestRequest,
)
from charlie_work.github_transport.capability import resolve_capability
from charlie_work.instrumentation import close_db
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_no_remote import no_remote_result
from charlie_work.paths import runtime_paths
from charlie_work.supervise import _self_deploy_state_path


def test_auth_status_sends_the_cli_request_to_the_gh_adapter(tmp_path: Path) -> None:
    gh_adapter = FakeAdapter(
        "gh", [Response(200, (), "hello\n", "gh", returncode=0)], token="tok-1"
    )
    github, http, gh_adapter = make_github(tmp_path, gh=gh_adapter)

    result = github.auth_status()

    assert result.ok is True
    assert result.value == "hello"
    assert gh_adapter.requests == [CliRequest(CliCommand.AUTH_STATUS)]
    assert http.calls == []


def test_auth_status_failure_is_a_value_with_todays_text(tmp_path: Path) -> None:
    outcome = Response(0, (), "not logged in\n", "gh", returncode=1)
    with pytest.raises(GitHubError) as excinfo:
        raise_for_failure(outcome)
    expected = str(excinfo.value)
    github, _http, _gh = make_github(tmp_path, gh=FakeAdapter("gh", [outcome], token="tok-1"))

    result = github.auth_status()

    assert result.ok is False
    assert result.error == expected


def test_auth_status_books_the_diagnostics_capability(tmp_path: Path) -> None:
    labels: list[str] = []

    def recording(request: object) -> Response:
        labels.append(resolve_capability(request))
        return Response(200, (), "hello\n", "gh", returncode=0)

    github, _http, _gh = make_github(
        tmp_path,
        gh=FakeAdapter("gh", token="tok-1", handler=recording),
    )

    github.auth_status()

    assert labels == ["diagnostics"]


def test_auth_status_on_local_and_fake_backends(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")

    assert local.auth_status() == no_remote_result()
    assert FakeGitHub().auth_status().ok is True


def test_fake_auth_status_replays_a_run_override() -> None:
    replayed: list[tuple[list[str], bool, bool]] = []

    class ReplayFake(FakeGitHub):
        def run(
            self,
            args: list[str],
            *,
            json_output: bool = False,
            allow_failure: bool = False,
        ) -> Any:
            replayed.append((list(args), json_output, allow_failure))
            return "replayed"

    result = ReplayFake().auth_status()

    assert result.ok is True
    assert result.value == "replayed"
    assert replayed == [(["auth", "status"], False, False)]


def test_fake_auth_status_replays_a_run_failure_as_a_value() -> None:
    class ReplayFake(FakeGitHub):
        def run(self, args: list[str], **kwargs: Any) -> Any:
            raise GitHubError("boom")

    result = ReplayFake().auth_status()

    assert result.ok is False
    assert result.error == "boom"


class _AuthStatusSequenceGitHub:
    def __init__(self) -> None:
        self._results = [op_ok("Logged in"), op_failed("boom")]

    def auth_status(self):
        if len(self._results) > 1:
            return self._results.pop(0)
        return self._results[0]

    def label_list(self) -> list[dict[str, str]]:
        return []


def _run_auth_row(repo_root: Path, tmp_path: Path, gh: Any) -> Any:
    config = OrchestratorConfig()
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    try:
        _ok, checks = run_doctor(
            repo_root,
            paths,
            config,
            None,
            gh,
            fleet_dir_override=str(tmp_path / "fleet"),
        )
    finally:
        close_db(paths.state_file)
        close_db(_self_deploy_state_path(repo_root))
    return next(check for check in checks if check.name == "gh auth")


def test_doctor_gh_auth_row_text_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/gh" if name == "gh" else None)
    monkeypatch.setattr(doctor, "orchestrator_root", lambda: repo_root)
    gh = _AuthStatusSequenceGitHub()

    first = _run_auth_row(repo_root, tmp_path, gh)
    second = _run_auth_row(repo_root, tmp_path, gh)

    assert first.detail == "authenticated"
    assert second.detail == "boom"


def _healthy_probe_reply(request: Any) -> Any:
    if isinstance(request, GraphQLRequest):
        return ok({"data": {}})
    if isinstance(request, RestRequest):
        if request.route.endswith("/labels"):
            return ok([{"name": "agent:queued"}])
        if request.route.endswith("/actions/runs"):
            return ok({"workflow_runs": []})
    return ok([])


def _probe_github(
    tmp_path: Path, handler: Any = _healthy_probe_reply
) -> tuple[Any, FakeAdapter, Any]:
    http = FakeAdapter("http", handler=handler)
    github, http, gh_adapter = make_github(tmp_path, http=http)
    return github, http, gh_adapter


def test_field_list_report_has_one_check_per_registered_list(tmp_path: Path) -> None:
    github, _http, _gh = _probe_github(tmp_path)

    report = github.field_list_report()

    probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)
    assert [check.constant for check in report] == [constant for constant, _, _ in probes]
    assert [check.field_count for check in report] == [
        len(fields.split(",")) for _, fields, _ in probes
    ]
    assert all(not check.rejected and not check.unavailable for check in report)

    fake_report = FakeGitHub().field_list_report()
    assert [check.constant for check in fake_report] == [constant for constant, _, _ in probes]
    assert all(not check.rejected and not check.unavailable for check in fake_report)


def test_field_list_report_names_rejected_fields(tmp_path: Path) -> None:
    def handler(request: Any) -> Any:
        if isinstance(request, GraphQLRequest) and "additions" in request.document:
            return graphql_failure(
                "Field 'additions' doesn't exist on type 'PullRequest'", "undefinedField"
            )
        return _healthy_probe_reply(request)

    github, _http, _gh = _probe_github(tmp_path, handler)

    report = github.field_list_report()

    by_constant = {check.constant: check for check in report}
    assert by_constant["PR_VIEW_FIELDS"].rejected == ("additions",)
    assert all(
        not check.rejected and not check.unavailable
        for check in report
        if check.constant != "PR_VIEW_FIELDS"
    )


def test_field_list_report_stops_on_unavailable_and_never_raises(tmp_path: Path) -> None:
    gh_adapter = FakeAdapter(
        "gh",
        [
            token_ok("tok-1"),
            Response(401, (), "token expired\n", "gh", returncode=1),
        ],
    )
    http = FakeAdapter(
        "http",
        handler=lambda _request: ok({"message": "Bad credentials"}, status=401),
    )
    github, http, gh_adapter = make_github(tmp_path, http=http, gh=gh_adapter)

    report = github.field_list_report()

    assert report
    assert all(check.unavailable for check in report)
    assert len({check.unavailable for check in report}) == 1
    assert len(http.api_requests) == 1
    assert len(gh_adapter.api_requests) == 1


def test_field_list_report_marks_everything_unavailable_without_a_slug(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)
    http = FakeAdapter("http", handler=lambda _request: ok([]))
    gh_adapter = FakeAdapter("gh", token="tok-1")
    github = GitHub(
        repo_root,
        runtime=OrchestratorConfig().runtime,
        adapters=Adapters(http=http, gh=gh_adapter),
    )

    report = github.field_list_report()

    probes = field_list_probes(RECONCILE_PR_FIELDS, RECONCILE_ISSUE_FIELDS)
    assert len(report) == len(probes)
    assert all(check.unavailable for check in report)
    assert http.calls == []
    assert gh_adapter.calls == []


def test_field_list_report_books_diagnostics_and_leaves_the_stamp_alone(tmp_path: Path) -> None:
    capabilities: list[str] = []

    def recording(request: Any) -> Any:
        capabilities.append(resolve_capability(request))
        return _healthy_probe_reply(request)

    github, _http, _gh = _probe_github(tmp_path, recording)

    github.field_list_report()

    entries = github._transport_v2.take_spend().entries
    assert entries
    assert {entry.capability for entry in entries} == {"diagnostics"}
    assert set(capabilities) == {"diagnostics"}
    assert not (tmp_path / ".var" / "charlie-work" / STAMP_FILENAME).exists()


def test_doctor_field_list_rows_never_pass_without_proof() -> None:
    from charlie_work.github_capabilities.diagnostics import FieldListCheck

    class Report:
        def field_list_report(self) -> tuple[FieldListCheck, ...]:
            return (
                FieldListCheck("ONE_FIELDS", 3),
                FieldListCheck("TWO_FIELDS", 2, rejected=("a", "b")),
                FieldListCheck("THREE_FIELDS", 1, unavailable="probe inconclusive"),
            )

    rows: list[tuple[str, bool, str]] = []

    def add(name: str, passed: bool, detail: str, *, severity: str = "error") -> None:
        rows.append((name, passed, detail))

    doctor._validate_gh_field_lists(add, Report())

    assert rows == [
        ("gh field list: ONE_FIELDS", True, "valid (3 fields)"),
        ("gh field list: TWO_FIELDS", False, "invalid field(s): a, b"),
        (
            "gh field list: THREE_FIELDS",
            False,
            "probe failed (not a field error): probe inconclusive",
        ),
    ]
