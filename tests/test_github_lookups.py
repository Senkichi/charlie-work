from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from _fake_transport import (
    FakeAdapter,
    connection_page,
    graphql_failure,
    graphql_ok,
    make_github,
    ok,
    sent,
)
from _fakes_github import FakeGitHub
from _fakes_github_ops import op_ok
from _worktree_fixtures import _init_repo

from charlie_work.config import RuntimeConfig
from charlie_work.github import GitHub
from charlie_work.github_capabilities.cross_repo_blockers import CrossRepoBlocker
from charlie_work.github_capabilities.lookups import (
    head_prs_read,
    issue_state_read,
    merge_state_read,
)
from charlie_work.github_transport import Adapters
from charlie_work.github_transport.capability import current_capability
from charlie_work.github_transport.json_read import JsonRead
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


def test_worktree_read_builders_equal_todays_reads() -> None:
    branch = "agent/issue-7-x"

    assert head_prs_read(branch) == JsonRead(
        "pr", "list", "number", state="all", head=branch, limit=30
    )
    assert merge_state_read(7) == JsonRead("pr", "view", "state,mergedAt,headRefOid", number=7)
    assert issue_state_read(7) == JsonRead("issue", "view", "state", number=7)


def test_worktree_reads_answer_values_through_the_guard(tmp_path: Path) -> None:
    merged_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    github, _http, _gh = make_github(
        tmp_path,
        http=FakeAdapter(
            "http",
            [
                graphql_ok(
                    {
                        "repository": {
                            "pullRequest": {
                                "state": "MERGED",
                                "mergedAt": merged_at,
                                "headRefOid": "abc123",
                            }
                        }
                    }
                ),
                graphql_ok({"repository": {"issueOrPullRequest": {"state": "CLOSED"}}}),
                graphql_failure("pull request vanished"),
            ],
        ),
    )

    merged = github.pr_merge_state(7)
    issue = github.issue_state(7)
    failed = github.pr_merge_state(7)

    assert merged.ok is True
    assert merged.value == {
        "state": "MERGED",
        "mergedAt": merged_at,
        "headRefOid": "abc123",
    }
    assert issue.value == {"state": "CLOSED"}
    assert failed.ok is False
    assert failed.error is not None and "pull request vanished" in failed.error


def _github_without_origin(repo_root: Path) -> GitHub:
    return GitHub(
        repo_root,
        dry_run=False,
        runtime=RuntimeConfig(),  # type: ignore[arg-type]
        adapters=Adapters(http=FakeAdapter("http", [ok({})]), gh=FakeAdapter("gh", token="t")),
    )


def test_worktree_reads_decline_when_the_slug_is_unresolvable(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    github = _github_without_origin(repo_root)

    results = [
        github.pr_numbers_for_head("agent/issue-7-x"),
        github.pr_merge_state(7),
        github.issue_state(7),
    ]

    for result in results:
        assert result.ok is False
        assert result.error is not None and "origin" in result.error


def test_worktree_reads_book_the_lookups_capability(tmp_path: Path) -> None:
    github, _http, _gh = make_github(
        tmp_path,
        http=FakeAdapter("http", [connection_page("pullRequests", [])]),
    )

    github.pr_numbers_for_head("agent/issue-7-x")

    assert [entry.capability for entry in github._transport_v2.take_spend().entries] == ["lookups"]


def test_worktree_reads_on_local_and_fake_backends(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")

    assert local.pr_numbers_for_head("agent/issue-7-x") == no_remote_result()
    assert local.pr_merge_state(7) == no_remote_result()
    assert local.issue_state(7) == no_remote_result()

    fake = FakeGitHub()
    for result in (
        fake.pr_numbers_for_head("agent/issue-7-x"),
        fake.pr_merge_state(7),
        fake.issue_state(7),
    ):
        assert result.ok is False
        assert result.error == "unknown"

    scripted = op_ok({"state": "CLOSED"})
    fake.ops.answer("issue_state", scripted)

    assert fake.issue_state(7) is scripted


def test_fake_worktree_read_replays_a_run_override() -> None:
    replayed: list[tuple[list[str], bool, bool]] = []
    answer = op_ok([{"number": 4}])

    class ReplayFake(FakeGitHub):
        def run(
            self,
            args: list[str],
            *,
            json_output: bool = False,
            allow_failure: bool = False,
        ) -> Any:
            replayed.append((list(args), json_output, allow_failure))
            return answer

    result = ReplayFake().pr_numbers_for_head("agent/issue-7-x")

    assert result is answer
    assert replayed == [
        (
            ["pr", "list", "--head", "agent/issue-7-x", "--state", "all", "--json", "number"],
            True,
            True,
        )
    ]
