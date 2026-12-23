from __future__ import annotations

import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import (
    _REAL_PR824_BODY_EXCERPT,
    _gh_dispatch,
    _load_heartbeat_check,
    _make_repo,
    _stale_mention_gh_dispatch,
)


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Repro:\n\n1. Paste:\n\n    ```\n    see #123\n    ```\n", set()),
        ("- ex:\n\t```\n\tsee #124\n\t```\n", set()),
        ("top #125\n", {125}),
        ("1. step\n\n    ```\n    code\n    ```\n\nreal #126\n", {126}),
    ],
    ids=[
        "numbered-step-fence",
        "tab-fence-under-bullet",
        "control-top-level",
        "control-after-fence",
    ],
)
def test_mentioned_issue_numbers_ignores_list_nested_fences(
    hb: ModuleType, body: str, expected: set[int]
) -> None:
    assert hb._mentioned_issue_numbers(body) == expected


def test_mentioned_issue_numbers_extracts_817_from_real_pr824_body(hb: ModuleType) -> None:
    assert hb._mentioned_issue_numbers(_REAL_PR824_BODY_EXCERPT) == {817}


def test_branch_issue_number_extracts_817_from_real_pr824_branch(hb: ModuleType) -> None:
    assert hb._branch_issue_number("fix/817-fleet-health-latch") == 817


def test_branch_issue_number_ignores_agent_issue_prefixed_branch(hb: ModuleType) -> None:
    assert (
        hb._branch_issue_number("agent/issue-414-feat-review-line-content-carry-forward") is None
    )


def test_mentioned_issue_numbers_suppresses_negated_reference(hb: ModuleType) -> None:
    assert hb._mentioned_issue_numbers("This does not fix #817.") == set()
    assert hb._mentioned_issue_numbers("A completely unrelated change fixes #900.") == {900}


def test_mentioned_issue_numbers_suppresses_quoted_reference(hb: ModuleType) -> None:
    text = 'The bug looked the same as "Fixes #649" from before.'
    assert hb._mentioned_issue_numbers(text) == set()


def test_mentioned_issue_numbers_strips_fenced_code_blocks(hb: ModuleType) -> None:
    text = "See below:\n```\nraise ValueError('#404')\n```\nBut really see #817."
    assert hb._mentioned_issue_numbers(text) == {817}


def _init_test_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)


def _commit(repo: Path, filename: str, message: str) -> None:
    (repo / filename).write_text(filename, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, check=True)


def test_get_merged_commit_messages_parses_real_local_history(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_test_git_repo(repo)
    _commit(repo, "a.txt", "first commit\n\nrefs #123")
    _commit(repo, "b.txt", "second commit, unrelated")

    ok, commits, err = hb.get_merged_commit_messages(repo, limit=10)
    assert ok, err
    assert len(commits) == 2
    messages = [message for _, message in commits]
    assert any("refs #123" in message for message in messages)
    assert any("second commit, unrelated" in message for message in messages)


def test_get_merged_commit_messages_error_on_non_git_dir(hb: ModuleType, tmp_path: Path) -> None:
    ok, commits, err = hb.get_merged_commit_messages(tmp_path, limit=10)
    assert not ok
    assert commits == []
    assert err


_REAL_PR864_SQUASH_COMMIT_EXCERPT = """\
* feat(heartbeat): surface error-level events with no consumer (refs #866)

self_deploy_alarm and every other member of instrumentation._ERROR_KINDS
(PR #865's supervisor_zero_pass_alarm included) are emitted, classified
error-level, documented, and unit-tested -- but nothing in the codebase
ever reads them back. A human had to manually open events.db and know
which kind string to search for.

check_error_events(report, repo, baseline) closes that gap by filtering
each repo's events.db on the level column persisted at write time by
_classify_level, so coverage is derived rather than a restated kind list
-- new alarm kinds are picked up with zero changes here. Missing/unreadable
events.db degrades to a reported ANOMALY (never an exception), which is
the deliberate point of disagreement with check_loop_pass_freshness's
"missing db = OK, no history yet" convention: this check's whole job is
"did any alarm fire," so an unreadable db is a repo it cannot vouch for.
Timestamps are compared in Python against baseline, never in SQL, per the
same ISO T/Z-vs-SQLite-space-format trap check_loop_pass_freshness already
guards against."""


def test_mentioned_issue_numbers_extracts_866_from_real_pr864_commit_excerpt(
    hb: ModuleType,
) -> None:
    assert 866 in hb._mentioned_issue_numbers(_REAL_PR864_SQUASH_COMMIT_EXCERPT)


def test_get_merged_commit_messages_extracts_866_from_real_squash_commit_shape(
    hb: ModuleType, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_test_git_repo(repo)
    _commit(repo, "unrelated.txt", "unrelated setup commit, PR #1")
    _commit(repo, "heartbeat.py", _REAL_PR864_SQUASH_COMMIT_EXCERPT)

    ok, commits, err = hb.get_merged_commit_messages(repo, limit=10)
    assert ok, err
    matches = [sha for sha, message in commits if 866 in hb._mentioned_issue_numbers(message)]
    assert matches, "expected the seeded commit to reference #866"


def test_check_stale_open_issue_mentions_catches_817_824_reproduction(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        merged_prs=[
            {
                "number": 824,
                "headRefName": "fix/817-fleet-health-latch",
                "title": "fix: feed recovery observations into fleet health digest",
                "body": _REAL_PR824_BODY_EXCERPT,
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#817" in report.lines[-1]
    assert "PR #824" in report.lines[-1]


def test_check_stale_open_issue_mentions_catches_866_864_reproduction_via_commit(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[866],
        merged_prs=[
            {
                "number": 864,
                "headRefName": "fix/heartbeat-loop-pass-staleness",
                "title": "feat(heartbeat): detect fleet loop-pass stall that log freshness cannot see",
                "body": "Adds check_loop_pass_freshness. No mention of any other issue here.",
                "closingIssuesReferences": [],
                "mergedAt": "2026-08-01T02:13:00Z",
            }
        ],
    )
    monkeypatch.setattr(
        hb,
        "get_merged_commit_messages",
        lambda root, limit: (
            True,
            [
                ("740484f", "feat(heartbeat): loop-pass stall (#864)"),
                (
                    "e93fe13",
                    "feat(heartbeat): surface error-level events with no consumer (#866)",
                ),
            ],
            "",
        ),
    )

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#866" in report.lines[-1]
    assert "commit e93fe13" in report.lines[-1]


def test_issue_mention_occurrences_marks_real_866_commit_non_closing(
    hb: ModuleType,
) -> None:
    occurrences = hb.issue_mention_occurrences(_REAL_PR864_SQUASH_COMMIT_EXCERPT)
    assert (866, True) in occurrences


def test_check_stale_open_issue_mentions_no_label_filter_or_state_json(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    captured: list[list[str]] = []
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        merged_prs=[],
        captured=captured,
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    def _fail_if_called() -> None:
        raise AssertionError("check_stale_open_issue_mentions must never read state.json")

    monkeypatch.setattr(hb, "load_state", _fail_if_called)

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    issue_list_calls = [args for args in captured if args[:2] == ["issue", "list"]]
    assert issue_list_calls, "expected an `issue list` call"
    assert "--label" not in issue_list_calls[0]
    assert "automated-ready" not in issue_list_calls[0]


def test_check_stale_open_issue_mentions_ok_when_issue_closed(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[],
        merged_prs=[
            {
                "number": 824,
                "headRefName": "fix/817-fleet-health-latch",
                "title": "t",
                "body": _REAL_PR824_BODY_EXCERPT,
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly
    assert "stale_mentions=0" in report.lines[-1]


def test_check_stale_open_issue_mentions_ok_when_no_reference(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[900],
        merged_prs=[
            {
                "number": 1,
                "headRefName": "fix/unrelated-cleanup",
                "title": "unrelated",
                "body": "nothing to see here",
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-01T00:00:00Z",
            }
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly


def test_check_stale_open_issue_mentions_never_issues_mutating_gh_calls(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    captured: list[list[str]] = []
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        merged_prs=[
            {
                "number": 824,
                "headRefName": "fix/817-fleet-health-latch",
                "title": "t",
                "body": _REAL_PR824_BODY_EXCERPT,
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
        captured=captured,
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert captured, "expected at least one gh call"
    for args in captured:
        assert args[1] == "list", f"non-read gh subcommand invoked: {args}"


def test_check_stale_open_issue_mentions_negated_reference_not_reported(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        merged_prs=[
            {
                "number": 900,
                "headRefName": "fix/900-something-else",
                "title": "t",
                "body": "This change does not fix #817, it is unrelated.",
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly


def test_check_stale_open_issue_mentions_quoted_reference_not_reported(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[649],
        merged_prs=[
            {
                "number": 788,
                "headRefName": "fix/negated-phrase-bug",
                "title": "t",
                "body": 'Demonstrates the negated-phrase bug: the same as "Fixes #649" from before.',
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly


def test_check_stale_open_issue_mentions_output_bounded(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    numbers = list(range(1, 26))
    body = " ".join(f"#{n}" for n in numbers)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=numbers,
        merged_prs=[
            {
                "number": 1,
                "headRefName": "fix/many-refs",
                "title": "t",
                "body": body,
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    line = report.lines[-1]
    detail = line.split("closure path: ", 1)[1].split(" (open=", 1)[0]
    parts = detail.split("; ")
    assert len(parts) == hb.STALE_MENTION_REPORT_CAP + 1
    assert parts[-1] == "+5 more"


def test_check_stale_open_issue_mentions_anomaly_on_open_issue_list_failure(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)

    def handler(args: list[str], cwd: Path) -> tuple[bool, Any, str]:
        return False, None, "gh exploded"

    _gh_dispatch(monkeypatch, hb, handler)
    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)
    assert report.anomaly
    assert "gh exploded" in report.lines[-1]


def test_check_stale_open_issue_mentions_anomaly_on_merged_pr_list_failure(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)

    def handler(args: list[str], cwd: Path) -> tuple[bool, Any, str]:
        if args[:2] == ["issue", "list"]:
            return True, [], ""
        return False, None, "merged pr list exploded"

    _gh_dispatch(monkeypatch, hb, handler)
    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)
    assert report.anomaly
    assert "merged pr list exploded" in report.lines[-1]


def test_check_stale_open_issue_mentions_degrades_gracefully_when_git_log_fails(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        merged_prs=[
            {
                "number": 824,
                "headRefName": "fix/817-fleet-health-latch",
                "title": "t",
                "body": _REAL_PR824_BODY_EXCERPT,
                "closingIssuesReferences": [],
                "mergedAt": "2026-07-31T17:51:40Z",
            }
        ],
    )
    monkeypatch.setattr(
        hb, "get_merged_commit_messages", lambda root, limit: (False, [], "git log failed")
    )

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#817" in report.lines[-1]
    assert "commit-message scan degraded" in report.lines[-1]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Run ```charlie\nverdict #124``` to record it.\n", set()),
        ("Run ```charlie\nverdict #124``` then see #127\n", {127}),
        ("Run ``` alone\nsee #128\n", {128}),
    ],
    ids=["multiline-inline-span", "mention-after-span", "control-unpaired"],
)
def test_mentioned_issue_numbers_ignores_multiline_inline_triple_backtick_span(
    hb: ModuleType, body: str, expected: set[int]
) -> None:
    assert hb._mentioned_issue_numbers(body) == expected
