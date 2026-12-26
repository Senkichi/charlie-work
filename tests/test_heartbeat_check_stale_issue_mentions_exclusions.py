from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import (
    _REAL_PR824_BODY_EXCERPT,
    _load_heartbeat_check,
    _make_repo,
    _stale_mention_gh_dispatch,
)


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


@pytest.mark.parametrize(
    "body",
    [
        "Refs #700",
        "Ref #700",
        "Related #700",
        "See #700 for the design notes",
        "follow-up #700",
        "followup #700",
        "follow up to #700",
        "deferred #700",
        "deferral for #700",
        "part of #700",
        "filed as #700",
        "Refs: #700",
        "Refs #700, #701",
        "(refs #700)",
        "Refs #700\n\nFixed for real in #701",
    ],
    ids=[
        "refs",
        "ref",
        "related",
        "see",
        "follow-up-hyphen",
        "followup-bare",
        "follow-up-spaced",
        "deferred",
        "deferral",
        "part-of",
        "filed-as",
        "refs-colon",
        "refs-enumeration",
        "refs-parenthesized",
        "refs-cross-clause",
    ],
)
def test_issue_mention_occurrences_non_closing_contexts(hb: ModuleType, body: str) -> None:
    occurrences = hb.issue_mention_occurrences(body)
    assert (700, True) in occurrences


def test_issue_mention_occurrences_for_issue_817_positive_control(hb: ModuleType) -> None:
    assert hb.issue_mention_occurrences("For issue #817: the deferred refactor") == [(817, False)]
    assert hb.issue_mention_occurrences("Fixes #817, deferred cleanup remains") == [(817, False)]


def test_issue_mention_occurrences_per_occurrence_not_per_issue(hb: ModuleType) -> None:
    occurrences = hb.issue_mention_occurrences("Refs #5 for background.\nActually fixed #5.")
    assert (5, True) in occurrences
    assert (5, False) in occurrences


def _merged_pr(number: int, body: str, **extra: Any) -> dict[str, Any]:
    pr = {
        "number": number,
        "headRefName": "fix/unrelated",
        "title": "t",
        "body": body,
        "closingIssuesReferences": [],
        "mergedAt": "2026-09-30T00:00:00Z",
    }
    pr.update(extra)
    return pr


def test_check_stale_open_issue_mentions_excludes_refs_mentions(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700, 701],
        merged_prs=[_merged_pr(9, "Refs #700 (deferred re-key, filed as #701)")],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly
    assert "stale_mentions=0" in report.lines[-1]
    assert "excluded_refs=2" in report.lines[-1]


def test_check_stale_open_issue_mentions_reports_excluded_counts_in_anomaly(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700, 817],
        merged_prs=[_merged_pr(9, "Refs #700. For issue #817: done for real.")],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#817" in report.lines[-1]
    assert "#700" not in report.lines[-1]
    assert "excluded_refs=1" in report.lines[-1]


@pytest.mark.parametrize(
    "labels",
    [
        ["blocked"],
        ["needs-design"],
        ["human-action"],
        ["tracker"],
        ["umbrella"],
        ["epic"],
        ["agent:queued"],
        ["agent:in-progress"],
        ["agent:operator-queue"],
    ],
    ids=[
        "blocked",
        "needs-design",
        "human-action",
        "tracker",
        "umbrella",
        "epic",
        "agent-queued",
        "agent-in-progress",
        "agent-operator-queue",
    ],
)
def test_check_stale_open_issue_mentions_excludes_parked_and_active_labels(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path, labels: list[str]
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700],
        open_labels={700: labels},
        merged_prs=[_merged_pr(9, "Fixed for real in #700")],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly
    assert "excluded_labels=1" in report.lines[-1]


def test_check_stale_open_issue_mentions_unlabeled_issue_still_flags(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        merged_prs=[_merged_pr(824, _REAL_PR824_BODY_EXCERPT)],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#817" in report.lines[-1]
    assert "excluded_labels=0" in report.lines[-1]


def test_check_stale_open_issue_mentions_armed_issue_still_flags(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[817],
        open_labels={817: ["automated-ready"]},
        merged_prs=[_merged_pr(824, _REAL_PR824_BODY_EXCERPT)],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#817" in report.lines[-1]


def test_check_stale_open_issue_mentions_configured_lifecycle_rename_exempts(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.config_path.write_text("labels:\n  in_progress: fleet-working\n", encoding="utf-8")
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700],
        open_labels={700: ["fleet-working"]},
        merged_prs=[_merged_pr(9, "Fixed for real in #700")],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly
    assert "excluded_labels=1" in report.lines[-1]


def test_check_stale_open_issue_mentions_configured_parked_labels(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.config_path.write_text(
        "heartbeat:\n  stale_mention_parked_labels: [custom-park]\n",
        encoding="utf-8",
    )
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700, 701],
        open_labels={700: ["custom-park"], 701: ["blocked"]},
        merged_prs=[
            _merged_pr(9, "Fixed for real in #700"),
            _merged_pr(10, "Fixed for real in #701"),
        ],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#701" in report.lines[-1]
    assert "#700" not in report.lines[-1]
    assert "excluded_labels=1" in report.lines[-1]


def test_check_stale_open_issue_mentions_reports_config_load_error(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.config_path.write_text("- not a mapping\n", encoding="utf-8")
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700],
        merged_prs=[_merged_pr(9, "Fixed for real in #700")],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#700" in report.lines[-1]
    assert "config load degraded" in report.lines[-1]
    assert "expected a mapping" in report.lines[-1]


@pytest.mark.parametrize(
    "author",
    [
        {"login": "dependabot[bot]"},
        {"login": "renovate[bot]"},
        {"login": "dependabot"},
        {"login": "renovate"},
        {"login": "someone", "is_bot": True},
        {"login": "someone", "type": "Bot"},
    ],
    ids=[
        "dependabot-bot-login",
        "renovate-bot-login",
        "dependabot-bare",
        "renovate-bare",
        "is_bot-flag",
        "type-Bot",
    ],
)
def test_check_stale_open_issue_mentions_excludes_bot_authors(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path, author: dict[str, Any]
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700],
        merged_prs=[_merged_pr(9, "Bump deps, see changelog for #700", author=author)],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly
    assert "excluded_bots=1" in report.lines[-1]


@pytest.mark.parametrize(
    "author",
    [
        {"login": "senkichi"},
        {"login": "octocat"},
        None,
    ],
    ids=["human-login", "other-human", "deleted-account"],
)
def test_check_stale_open_issue_mentions_human_authors_not_excluded(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path, author: Any
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[700],
        merged_prs=[_merged_pr(9, "Fixed for real in #700", author=author)],
    )
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#700" in report.lines[-1]


def test_check_stale_open_issue_mentions_fetches_labels_and_author(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    captured: list[list[str]] = []
    _stale_mention_gh_dispatch(monkeypatch, hb, open_numbers=[1], merged_prs=[], captured=captured)
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    issue_calls = [a for a in captured if a[:2] == ["issue", "list"]]
    pr_calls = [a for a in captured if a[:2] == ["pr", "list"]]
    assert issue_calls and pr_calls
    assert "number,labels" in issue_calls[0]
    assert "author" in pr_calls[0][pr_calls[0].index("--json") + 1]


def test_stale_mention_parked_labels_default_mirrors_heartbeat_config(
    hb: ModuleType,
) -> None:
    from charlie_work.config import HeartbeatConfig

    assert hb.STALE_MENTION_PARKED_LABELS_DEFAULT == frozenset(
        HeartbeatConfig().stale_mention_parked_labels
    )


_SWOLE_318_PARAGRAPH = (
    "Out of scope per the issue: a HealthKit counterpart to `HealthConnectGateway` "
    "(#223) and the iOS settings screen, which wait on the macOS host."
)


def test_issue_mention_occurrences_out_of_scope_paragraph_is_non_closing(hb: ModuleType) -> None:
    assert hb.issue_mention_occurrences(_SWOLE_318_PARAGRAPH) == [(223, True)]


@pytest.mark.parametrize(
    "body",
    [
        "This is deferred to #700.",
        "Left for #700 once the host exists",
        "Fixed the parser. Out of scope here: the exporter (#700)",
    ],
    ids=["deferred-to", "left-for", "marker-sentence-after-period"],
)
def test_issue_mention_occurrences_out_of_scope_markers(hb: ModuleType, body: str) -> None:
    assert (700, True) in hb.issue_mention_occurrences(body)


def test_issue_mention_occurrences_not_in_scope_never_flags(hb: ModuleType) -> None:
    assert (700, False) not in hb.issue_mention_occurrences("Not in scope: the importer (#700).")


def test_issue_mention_occurrences_out_of_scope_does_not_leak_across_sentences(
    hb: ModuleType,
) -> None:
    assert hb.issue_mention_occurrences("Out of scope: the exporter. Fixes #700") == [(700, False)]
    assert hb.issue_mention_occurrences("Out of scope: the exporter\nFixes #700") == [(700, False)]


def test_check_stale_open_issue_mentions_out_of_scope_does_not_flag_but_866_does(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _stale_mention_gh_dispatch(
        monkeypatch,
        hb,
        open_numbers=[223, 866],
        merged_prs=[_merged_pr(318, _SWOLE_318_PARAGRAPH)],
    )
    monkeypatch.setattr(
        hb,
        "get_merged_commit_messages",
        lambda root, limit: (
            True,
            [("abc1234", "fix: surface unconsumed error events (#866)")],
            "",
        ),
    )

    report = hb.Report()
    hb.check_stale_open_issue_mentions(report, repo)

    assert report.anomaly
    assert "#866" in report.lines[-1]
    assert "#223" not in report.lines[-1]
