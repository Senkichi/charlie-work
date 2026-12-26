from __future__ import annotations

from pathlib import Path
from typing import Any

from _fake_transport import FakeAdapter, make_github, ok, sent
from _fakes_github import FakeGitHub
from _fakes_github_ops import op_ok

from charlie_work.github_capabilities.cross_repo_blockers import CrossRepoBlocker
from charlie_work.github_transport.capability import current_capability
from charlie_work.github_transport.outcome import Outcome
from charlie_work.github_transport.request import Request
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_no_remote import no_remote_result


def test_issue_blocked_by_reads_the_native_dependency_list(tmp_path: Path) -> None:
    payload = [{"number": 2}]
    github, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(payload)]))

    result = github.issue_blocked_by(9)

    assert result.ok is True
    assert result.value == payload
    assert sent(http) == [
        ("GET", "repos/{owner}/{repo}/issues/9/dependencies/blocked_by", None),
    ]


def test_issue_blocked_by_http_failure_is_a_value(tmp_path: Path) -> None:
    github, _http, _ = make_github(
        tmp_path,
        http=FakeAdapter("http", [ok({"message": "Not Found"}, status=404)]),
    )

    result = github.issue_blocked_by(9)

    assert result.ok is False
    assert result.error


def test_issue_blocked_by_is_booked_under_lookups(tmp_path: Path) -> None:
    capabilities: list[str | None] = []

    def handler(request: Request) -> Outcome:
        capabilities.append(current_capability())
        return ok([])

    github, _http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))

    github.issue_blocked_by(9)

    assert capabilities == ["lookups"]


def test_local_file_github_issue_blocked_by_is_no_remote(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")

    assert local.issue_blocked_by(9) == no_remote_result()


def test_fake_issue_blocked_by_replays_a_run_override() -> None:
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
            if "dependencies" in " ".join(args):
                return [{"number": 2}]
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    result = ReplayFake().issue_blocked_by(9)

    assert result.ok is True
    assert result.value == [{"number": 2}]
    assert replayed == [
        (["api", "repos/{owner}/{repo}/issues/9/dependencies/blocked_by"], True, True),
    ]


def test_fake_issue_blocked_by_none_dependencies_response_is_failed() -> None:
    fake = FakeGitHub()
    fake.dependencies_response = None

    result = fake.issue_blocked_by(9)

    assert result.ok is False
    assert result.error == "no dependencies response"


def test_fake_issue_blocked_by_scripted_answer_wins() -> None:
    fake = FakeGitHub()
    fake.dependencies_response = [{"number": 2}]
    scripted = op_ok([{"number": 3}])
    fake.ops.answer("issue_blocked_by", scripted)

    assert fake.issue_blocked_by(9) is scripted
    assert fake.ops.calls_to("issue_blocked_by") == [((9,), {})]


def test_foreign_blocker_404_is_open_and_not_cached(tmp_path: Path) -> None:
    capabilities: list[str | None] = []

    def handler(request: Request) -> Outcome:
        capabilities.append(current_capability())
        return ok({"message": "Not Found"}, status=404)

    github, http, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))
    blocker = CrossRepoBlocker(5, "other/repo")

    assert github.are_issues_open([blocker]) == {blocker}

    assert sent(http) == [("GET", "repos/other/repo/issues/5", None)]
    assert capabilities == ["issues"]
    assert ("issue_open", "other/repo", 5) not in github._list_cache
