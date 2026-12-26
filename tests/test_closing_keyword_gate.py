from __future__ import annotations

import argparse

import pytest

from _fake_transport import FakeAdapter, graphql_ok, make_github, ok

from charlie_work import cli as cli_module
from charlie_work.closing_keyword_gate import (
    UnexpectedClosingReference,
    exclude_base_reachable_commits,
    find_unexpected_closing_references,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.github import (
    CLOSING_KEYWORD_PR_FIELDS,
)
from charlie_work.github_transport import GraphQLRequest, Request, Response
from charlie_work.github_transport.gh_json_fields import document_for
from charlie_work.issue_linking import iter_unnegated_closing_keyword_matches, linked_issue_number


def test_clean_when_only_the_intended_issue_is_referenced() -> None:
    findings = find_unexpected_closing_references(
        pr_body="Fixes #999999",
        commit_messages=["fix: do the thing\n\nFixes #999999"],
        intended_issue_number=999999,
    )
    assert findings == []


def test_flags_body_reference_to_an_issue_other_than_the_intended_one() -> None:
    findings = find_unexpected_closing_references(
        pr_body="Fixes #999999\n\nAlso closes #999998 as a drive-by.",
        commit_messages=[],
        intended_issue_number=999999,
    )
    assert len(findings) == 1
    finding = findings[0]
    assert finding.issue_number == 999998
    assert finding.source == "pr body"
    assert finding.matched_text.lower() == "closes #999998"


def test_flags_commit_message_reference_to_an_issue_other_than_the_intended_one() -> None:
    findings = find_unexpected_closing_references(
        pr_body="Fixes #999999",
        commit_messages=["fix: unrelated cleanup\n\nFixes #999997 as well"],
        intended_issue_number=999999,
    )
    assert len(findings) == 1
    assert findings[0].issue_number == 999997
    assert findings[0].source == "commit #1"


def test_multiple_commits_are_each_scanned_and_indexed_from_one() -> None:
    findings = find_unexpected_closing_references(
        pr_body="Fixes #999999",
        commit_messages=["wip", "fix: closes #999996 by mistake", "fixup"],
        intended_issue_number=999999,
    )
    assert len(findings) == 1
    assert findings[0].source == "commit #2"
    assert findings[0].issue_number == 999996


def test_negated_reference_is_not_flagged() -> None:
    findings = find_unexpected_closing_references(
        pr_body="",
        commit_messages=["chore: note that this does not fix #999993"],
        intended_issue_number=None,
    )
    assert findings == []


def test_intended_none_flags_every_unnegated_reference() -> None:
    findings = find_unexpected_closing_references(
        pr_body="Fixes #999995",
        commit_messages=["Resolves #999994"],
        intended_issue_number=None,
    )
    assert {finding.issue_number for finding in findings} == {999995, 999994}


def test_unexpected_closing_reference_is_a_frozen_dataclass() -> None:
    finding = UnexpectedClosingReference(
        issue_number=999995, source="pr body", matched_text="fix #999995"
    )
    with pytest.raises(AttributeError):
        finding.issue_number = 999994  # type: ignore[misc]


def test_shares_scanning_primitive_with_linked_issue_number() -> None:
    padded_body = "does not fix #999993. " + ("x" * 50) + " Fixes #999999"

    matches = list(iter_unnegated_closing_keyword_matches(padded_body))
    assert [int(match.group(1)) for match in matches] == [999999]

    assert (
        linked_issue_number(
            {"body": padded_body}, is_cross_repository=False, branch_prefix="agent/issue"
        )
        == 999999
    )

    findings = find_unexpected_closing_references(
        pr_body=padded_body, commit_messages=[], intended_issue_number=None
    )
    assert [finding.issue_number for finding in findings] == [999999]


# DO NOT edit this string to "clean it up" -- its exact wording (the quoted
_PR_788_COMMIT_MESSAGE = """fix(github): guard closing-keyword binding against negation, defang outbound reviewer prose (#788)

_CLOSING_KEYWORD_REF matched a closing keyword even inside a negated phrase
("does not fix #649" bound to issue 649 the same as "Fixes #649"). Two
independent failure modes exist: GitHub's own auto-close (not controllable
from this codebase) and charlie-work's own linked_issue_number label-transition
binding (fixable by guarding the match).

Inbound: linked_issue_number now rejects a closing-keyword match preceded by
a negation word/contraction (not/never/without/cannot/n't) within a 32-char
lookback window, scanning forward past a negated match instead of giving up
on the field so a later genuine match still binds. Biased toward the safe
direction: a missed binding leaves current label state; a false binding
silently marks live work done.

Outbound: a new defang_closing_keywords() rewrites "<keyword> #N" to
"<keyword> issue N" (number stays legible, binding syntax removed) wherever
reviewer-authored prose is embedded in a rework brief a worker reads and
copies into its own PR body/commit -- text this codebase cannot re-check with
linked_issue_number's guard once it leaves. Applied in
_render_required_changes_section (both the structured-findings and
summary-fallback tiers) and in _write_rework_prompt's dispatch_note slot --
a second, independent template interpolation point in prompts/rework.md that
carries the same reviewer summary text and was found leaking the raw keyword
through an integration test before this commit.

Addresses issue 781
"""


def test_pr788_actual_commit_message_is_detected_as_a_violation() -> None:
    findings = find_unexpected_closing_references(
        pr_body="",
        commit_messages=[_PR_788_COMMIT_MESSAGE],
        intended_issue_number=781,
    )
    assert len(findings) == 1
    finding = findings[0]
    assert finding.issue_number == 649
    assert finding.source == "commit #1"
    assert finding.matched_text.lower() == "fixes #649"


def test_pr788_commit_message_also_flagged_when_target_is_unresolved() -> None:
    findings = find_unexpected_closing_references(
        pr_body="",
        commit_messages=[_PR_788_COMMIT_MESSAGE],
        intended_issue_number=None,
    )
    assert [finding.issue_number for finding in findings] == [649]


def _commit(sha: str, message: str, parents: list[str]) -> dict:
    return {
        "sha": sha,
        "commit": {"message": message},
        "parents": [{"sha": parent} for parent in parents],
    }


def test_excludes_foreign_main_commits_reachable_from_merge_base() -> None:
    commits = [
        _commit("w1", "fix: do the thing", ["m0"]),
        _commit("merge", "Merge branch 'main' into agent/issue-x", ["w1", "m2"]),
        _commit("m2", "feat: foreign pr\n\nCloses #999997", ["m1"]),
        _commit("m1", "chore: earlier main commit", ["m0"]),
    ]

    kept = exclude_base_reachable_commits(commits, merge_base_sha="m2")

    assert [c["sha"] for c in kept] == ["w1", "merge"]


def test_merge_base_commit_itself_is_excluded_when_listed() -> None:
    commits = [_commit("w1", "fix: thing", ["mb"]), _commit("mb", "main tip", ["m0"])]

    kept = exclude_base_reachable_commits(commits, merge_base_sha="mb")

    assert [c["sha"] for c in kept] == ["w1"]


def test_merge_base_absent_from_list_excludes_nothing() -> None:
    commits = [_commit("w1", "fix: thing", ["m0"])]

    assert exclude_base_reachable_commits(commits, merge_base_sha="m0") == commits


def test_commit_without_sha_or_parents_is_kept() -> None:
    commits = [
        {"commit": {"message": "wip"}},
        _commit("m2", "feat: foreign\n\nCloses #999997", ["m1"]),
    ]

    kept = exclude_base_reachable_commits(commits, merge_base_sha="m2")

    assert kept == [{"commit": {"message": "wip"}}]


def test_pr_commits_extracts_raw_message_from_rest_shape(tmp_path) -> None:
    http = FakeAdapter(
        "http",
        [
            ok(
                [
                    {"sha": "abc123", "commit": {"message": "fix: thing\n\nFixes #999999"}},
                    {"sha": "def456", "commit": {"message": "wip"}},
                ]
            )
        ],
    )
    gh, http, _ = make_github(tmp_path, http=http)

    commits = gh.pr_commits(999992)

    assert [r.route for r in http.api_requests] == ["repos/octo/hello/pulls/999992/commits"]  # type: ignore[union-attr]
    assert commits is not None
    assert [c["commit"]["message"] for c in commits] == ["fix: thing\n\nFixes #999999", "wip"]


def test_pr_commits_returns_none_on_failure(tmp_path) -> None:
    gh, _, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"message": "Not Found"}, status=404)])
    )

    assert gh.pr_commits(999992) is None


class _FakeGitHubForCLI:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def pr_view(self, number: int, *, fields: str | None = None):
        return {
            "number": number,
            "body": "Fixes #999999",
            "headRefName": "agent/issue-999999-do-thing",
            "baseRefName": "main",
            "headRefOid": "headsha999992",
            "isCrossRepository": False,
        }

    def pr_commits(self, number: int):
        return [
            _commit(
                "c1",
                "fix: unrelated cleanup\n\nFixes #999997 as well",
                ["recordedbase"],
            )
        ]

    def compare(self, base: str, head: str):
        return {"merge_base_commit": {"sha": "recordedbase"}}


def _cli_args(pr: int) -> argparse.Namespace:
    return argparse.Namespace(repo=None, config=None, fleet_dir=None, dry_run=False, pr=pr)


def test_cli_closing_keyword_check_fails_on_unexpected_reference(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", _FakeGitHubForCLI)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is False
    assert result.data["intended_issue_number"] == 999999
    assert result.data["findings"] == [
        {"issue_number": 999997, "source": "commit #1", "matched_text": "Fixes #999997"}
    ]
    assert "999997" in result.message


def test_cli_closing_keyword_check_passes_when_clean(monkeypatch, tmp_path) -> None:
    class FakeGitHubClean(_FakeGitHubForCLI):
        def pr_commits(self, number: int):
            return [{"commit": {"message": "fix: unrelated cleanup\n\nFixes #999999 as well"}}]

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubClean)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is True
    assert result.data["findings"] == []


def test_cli_closing_keyword_check_passes_on_word_merely_ending_in_keyword(
    monkeypatch, tmp_path
) -> None:
    class FakeGitHubPrefix(_FakeGitHubForCLI):
        def pr_view(self, number: int, *, fields: str | None = None):
            pr = super().pr_view(number, fields=fields)
            pr["body"] = "Fixes #999999\n\nLint test cases: prefix #999997 and prefixes #999997."
            return pr

        def pr_commits(self, number: int):
            return [_commit("c1", "fix: do the thing\n\nFixes #999999", ["recordedbase"])]

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubPrefix)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is True, result.message
    assert result.data["findings"] == []


def test_cli_closing_keyword_check_still_fails_on_whole_keyword_other_issue(
    monkeypatch, tmp_path
) -> None:
    class FakeGitHubWholeKeyword(_FakeGitHubForCLI):
        def pr_view(self, number: int, *, fields: str | None = None):
            pr = super().pr_view(number, fields=fields)
            pr["body"] = "Fixes #999999\n\nfixes #999997"
            return pr

        def pr_commits(self, number: int):
            return [_commit("c1", "fix: do the thing\n\nFixes #999999", ["recordedbase"])]

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubWholeKeyword)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is False
    assert result.data["findings"] == [
        {"issue_number": 999997, "source": "pr body", "matched_text": "fixes #999997"}
    ]


def test_cli_closing_keyword_check_reports_fetch_failure(monkeypatch, tmp_path) -> None:
    class FakeGitHubNoCommits(_FakeGitHubForCLI):
        def pr_commits(self, number: int):
            return None

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubNoCommits)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is False
    assert "commits" in result.message


def test_cli_closing_keyword_check_excludes_commits_already_on_live_base(
    monkeypatch, tmp_path
) -> None:
    class FakeGitHubStaleBase(_FakeGitHubForCLI):
        def pr_commits(self, number: int):
            return [
                _commit("w1", "fix: do the thing\n\nFixes #999999", ["recordedbase"]),
                _commit(
                    "merge", "Merge branch 'main' into agent/issue-999999-do-thing", ["w1", "m2"]
                ),
                _commit("m2", "feat: foreign pr (#1234)\n\nCloses #999997", ["m1"]),
                _commit("m1", "chore: earlier main commit", ["recordedbase"]),
            ]

        def compare(self, base: str, head: str):
            assert base == "main"
            assert head == "headsha999992"
            return {"merge_base_commit": {"sha": "m2"}, "base_commit": {"sha": "m2"}}

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubStaleBase)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is True, result.message
    assert result.data["findings"] == []
    assert result.data["excluded_base_reachable_count"] == 2


def test_cli_closing_keyword_check_still_flags_pr_owned_commit_after_filter(
    monkeypatch, tmp_path
) -> None:
    class FakeGitHubStaleBaseOffTarget(_FakeGitHubForCLI):
        def pr_commits(self, number: int):
            return [
                _commit("w1", "fix: thing\n\nFixes #999997 as well", ["m2"]),
                _commit("m2", "feat: foreign pr\n\nCloses #999998", ["m1"]),
            ]

        def compare(self, base: str, head: str):
            return {"merge_base_commit": {"sha": "m2"}}

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubStaleBaseOffTarget)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is False
    assert result.data["findings"] == [
        {"issue_number": 999997, "source": "commit #1", "matched_text": "Fixes #999997"}
    ]
    assert result.data["excluded_base_reachable_count"] == 1


def test_cli_closing_keyword_check_fails_closed_when_merge_base_unresolvable(
    monkeypatch, tmp_path
) -> None:
    class FakeGitHubNoCompare(_FakeGitHubForCLI):
        def compare(self, base: str, head: str):
            return None

    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", FakeGitHubNoCompare)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is False
    assert "merge base" in result.message


def test_closing_keyword_pr_fields_excludes_statuscheckrollup() -> None:
    requested = set(CLOSING_KEYWORD_PR_FIELDS.split(","))
    assert "statusCheckRollup" not in requested
    assert requested == {
        "title",
        "body",
        "headRefName",
        "baseRefName",
        "headRefOid",
        "isCrossRepository",
    }


def test_cli_closing_keyword_check_queries_narrow_pr_view_fields_end_to_end(
    monkeypatch, tmp_path
) -> None:
    documents: list[str] = []

    def handler(request: Request) -> Response:
        if isinstance(request, GraphQLRequest):
            documents.append(request.document)
            assert "statusCheckRollup" not in request.document, (
                "closing-keyword-check must query CLOSING_KEYWORD_PR_FIELDS only -- "
                "a statusCheckRollup selection would re-trigger the GraphQL failure "
                "from run 30609781476"
            )
            assert request.document == document_for("pr", CLOSING_KEYWORD_PR_FIELDS, "view"), (
                "pr_view must select exactly the narrow field set"
            )
            return graphql_ok(
                {
                    "repository": {
                        "pullRequest": {
                            "title": "",
                            "body": "Fixes #999999",
                            "headRefName": "agent/issue-999999-do-thing",
                            "baseRefName": "main",
                            "headRefOid": "headsha999992",
                            "isCrossRepository": False,
                        }
                    }
                }
            )
        route = getattr(request, "route", "")
        if "pulls/999992/commits" in route:
            return ok(
                [
                    _commit(
                        "c1",
                        "fix: unrelated cleanup\n\nFixes #999997 as well",
                        ["recordedbase"],
                    )
                ]
            )
        if "/compare/" in route:
            return ok({"merge_base_commit": {"sha": "recordedbase"}})
        raise AssertionError(f"unexpected GitHub request in this test: {request}")

    real_gh, _, _ = make_github(tmp_path, http=FakeAdapter("http", handler=handler))
    monkeypatch.setattr(cli_module, "find_repo_root", lambda repo, explicit, **kw: tmp_path)
    monkeypatch.setattr(cli_module, "load_layered_config", lambda *a, **k: OrchestratorConfig())
    monkeypatch.setattr(cli_module, "GitHub", lambda *a, **k: real_gh)

    result = cli_module.run_closing_keyword_check_command(_cli_args(999992))

    assert result.ok is False
    assert result.data["findings"] == [
        {"issue_number": 999997, "source": "commit #1", "matched_text": "Fixes #999997"}
    ]
