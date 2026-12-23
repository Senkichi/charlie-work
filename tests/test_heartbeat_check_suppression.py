from __future__ import annotations

from datetime import datetime, timezone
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


def test_suppression_registry_missing_file_is_empty_and_noop(
    hb: ModuleType, tmp_path: Path
) -> None:
    entries, err = hb.load_suppression_registry(tmp_path / "does-not-exist.yaml")
    assert entries == []
    assert err is None

    report = hb.Report()
    assert report.suppressions == []
    report.anom("some-check", "some detail")
    assert report.lines == ["ANOMALY some-check: some detail"]
    assert report.anomaly
    assert report.suppression_summary() is None


def test_suppression_active_entry_matched_by_check_name_only(hb: ModuleType) -> None:
    entry = hb.SuppressionEntry(
        check="some-check", issue=42, expires="2099-01-01", repo=None, match=""
    )
    report = hb.Report(suppressions=[entry])
    report.anom("some-check", "42 things went sideways")

    assert report.lines == [
        "SUPPRESSED some-check: [#42 until 2099-01-01] 42 things went sideways"
    ]
    assert not report.anomaly


def test_suppression_narrowed_by_repo(hb: ModuleType) -> None:
    entry = hb.SuppressionEntry(
        check="some-check", issue=7, expires="2099-01-01", repo="owner/repo-a"
    )
    report = hb.Report(suppressions=[entry])

    report.anom("some-check owner/repo-b", "detail for repo b")
    assert report.lines[-1] == "ANOMALY some-check owner/repo-b: detail for repo b"
    assert report.anomaly

    report.anom("some-check owner/repo-a", "detail for repo a")
    assert (
        report.lines[-1]
        == "SUPPRESSED some-check owner/repo-a: [#7 until 2099-01-01] detail for repo a"
    )


def test_suppression_narrowed_by_substring(hb: ModuleType) -> None:
    entry = hb.SuppressionEntry(
        check="some-check", issue=9, expires="2099-01-01", match="known flaky condition"
    )
    report = hb.Report(suppressions=[entry])

    report.anom("some-check", "unrelated failure, never seen before")
    assert report.lines[-1] == "ANOMALY some-check: unrelated failure, never seen before"
    assert report.anomaly

    report.anom("some-check", "known flaky condition: count=3")
    assert (
        report.lines[-1]
        == "SUPPRESSED some-check: [#9 until 2099-01-01] known flaky condition: count=3"
    )


def test_suppression_expiry_boundary_expiring_today_is_expired(hb: ModuleType) -> None:
    now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
    entry = hb.SuppressionEntry(check="some-check", issue=5, expires="2026-09-30")
    report = hb.Report(suppressions=[entry], now=now)

    report.anom("some-check", "still happening")

    assert report.lines == [
        "ANOMALY some-check: [suppression #5 EXPIRED 2026-09-30] still happening"
    ]
    assert report.anomaly


def test_suppression_expiry_boundary_day_before_is_still_active(hb: ModuleType) -> None:
    now = datetime(2026, 9, 29, 23, 59, tzinfo=timezone.utc)
    entry = hb.SuppressionEntry(check="some-check", issue=5, expires="2026-09-30")
    report = hb.Report(suppressions=[entry], now=now)

    report.anom("some-check", "still happening")

    assert report.lines == ["SUPPRESSED some-check: [#5 until 2026-09-30] still happening"]
    assert not report.anomaly


def test_suppression_unmatched_accounting_in_summary(hb: ModuleType) -> None:
    now = datetime(2026, 8, 21, tzinfo=timezone.utc)
    matched_active = hb.SuppressionEntry(check="check-a", issue=1, expires="2099-01-01")
    unmatched_active = hb.SuppressionEntry(check="check-b", issue=2, expires="2099-01-01")
    matched_expired = hb.SuppressionEntry(check="check-c", issue=3, expires="2026-08-01")
    report = hb.Report(suppressions=[matched_active, unmatched_active, matched_expired], now=now)

    report.anom("check-a", "detail a")
    report.anom("check-c", "detail c")

    assert report.suppression_summary() == "active=2 expired=1 unmatched=1"


def test_suppression_no_suppressions_summary_is_none(hb: ModuleType) -> None:
    report = hb.Report()
    assert report.suppression_summary() is None


def test_suppression_malformed_yaml_fails_closed(hb: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "heartbeat-suppressions.yaml"
    path.write_text("check: [unterminated\n", encoding="utf-8")

    entries, err = hb.load_suppression_registry(path)

    assert entries == []
    assert err is not None
    assert "YAML parse error" in err


def test_suppression_malformed_entry_missing_required_field_fails_closed(
    hb: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "heartbeat-suppressions.yaml"
    path.write_text(
        "- check: some-check\n  issue: 1\n  note: missing expires\n",
        encoding="utf-8",
    )

    entries, err = hb.load_suppression_registry(path)

    assert entries == []
    assert err is not None
    assert "entry 0" in err

    report = hb.Report(suppressions=entries)
    report.anom("suppression-registry", err)
    assert report.anomaly
    assert report.lines == [f"ANOMALY suppression-registry: {err}"]


def test_suppression_malformed_entry_bad_repo_type_fails_closed(
    hb: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "heartbeat-suppressions.yaml"
    path.write_text(
        "- check: some-check\n  issue: 1\n  expires: '2099-01-01'\n  repo: 123\n",
        encoding="utf-8",
    )
    entries, err = hb.load_suppression_registry(path)
    assert entries == []
    assert err is not None
    assert "repo" in err


def test_suppression_integration_with_check_stale_open_issue_mentions(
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
    monkeypatch.setattr(hb, "get_merged_commit_messages", lambda root, limit: (True, [], ""))

    entry = hb.SuppressionEntry(
        check="stale-open-issue-mentions",
        issue=1361,
        expires="2099-01-01",
        repo="owner/repo",
        match="referenced by merged work",
    )
    report = hb.Report(suppressions=[entry])
    hb.check_stale_open_issue_mentions(report, repo)

    assert not report.anomaly
    assert report.lines[-1].startswith(
        "SUPPRESSED stale-open-issue-mentions owner/repo: [#1361 until 2099-01-01]"
    )
    assert "#817" in report.lines[-1]
    assert "PR #824" in report.lines[-1]


def test_seeded_registry_loads_and_matches_both_fleet_repos(hb: ModuleType) -> None:
    registry_path = Path(__file__).parent.parent / "scripts" / "heartbeat-suppressions.yaml"
    entries, err = hb.load_suppression_registry(registry_path)

    assert err is None
    assert not any(e.check == "stale-open-issue-mentions" for e in entries)


def test_seeded_registry_actually_suppresses_the_real_per_repo_check_name(
    hb: ModuleType,
) -> None:
    registry_path = Path(__file__).parent.parent / "scripts" / "heartbeat-suppressions.yaml"
    entries, err = hb.load_suppression_registry(registry_path)
    assert err is None

    for slug in (
        "Senkichi/charlie-work",
        "Senkichi/job-cannon",
        "Senkichi/jobcannon",
        "Senkichi/swole",
        "Senkichi/a-repo-not-yet-onboarded",
    ):
        report = hb.Report(suppressions=entries)
        check = f"stale-open-issue-mentions {slug}"
        detail = (
            "18 open issue(s) referenced by merged work with no closure path: "
            "#817 (PR #824 fix/817-fleet-health-latch) (open=18)"
        )
        report.anom(check, detail)

        assert report.anomaly, f"registry unexpectedly suppressed slug {slug}"
        assert report.lines[-1].startswith(f"ANOMALY {check}:")
