from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _fake_transport import FakeAdapter, make_github
from _fakes_github import FakeGitHub
from _fakes_github_ops import op_failed, op_ok

from charlie_work import doctor
from charlie_work.config import OrchestratorConfig
from charlie_work.doctor import run_doctor
from charlie_work.github import GitHubError
from charlie_work.github_capabilities._outcome import raise_for_failure
from charlie_work.github_transport import CliCommand, CliRequest, Response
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
