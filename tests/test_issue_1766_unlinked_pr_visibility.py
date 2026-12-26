from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub

from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import _LEVEL_BY_KIND, query_events
from charlie_work.paths import runtime_paths
from charlie_work.pr_unlinked_visibility import (
    UNLINKED_PR_NOTICE_KEY,
    UNLINKED_PR_SKIPPED_EVENT_KIND,
    UnlinkedPrFingerprint,
    compute_unlinked_pr_transition,
    summarize_unlinked_prs,
)
from charlie_work.state import StateLockBusy, load_state
from charlie_work.workflow import OrchestratorApp

import charlie_work.orchestration.github_ops_unlinked_prs as github_ops_unlinked_prs


def _make_app(
    tmp_path: Path,
    gh: FakeGitHub,
    config: OrchestratorConfig | None = None,
    *,
    dry_run: bool = False,
) -> OrchestratorApp:
    config = config or OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run)


def _dependabot_pr(
    number: int = 900,
    *,
    head_sha: str = "sha-900",
    mergeable: str = "MERGEABLE",
    merge_state_status: str = "CLEAN",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": "Bump requests from 2.28.0 to 2.31.0",
        "url": f"https://example.test/pull/{number}",
        "headRefName": "dependabot/pip/requests-2.31.0",
        "baseRefName": "main",
        "headRefOid": head_sha,
        "mergeStateStatus": merge_state_status,
        "mergeable": mergeable,
        "body": "Bumps requests from 2.28.0 to 2.31.0.",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
        "author": {"login": "dependabot", "type": "Bot"},
    }


def _linked_pr(number: int = 456, issue: int = 123) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Fix #{issue}: search",
        "url": f"https://example.test/pull/{number}",
        "headRefName": f"agent/issue-{issue}-fix-search",
        "baseRefName": "main",
        "headRefOid": f"sha-{number}",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "body": f"Closes #{issue}",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
        "author": {"login": "some-worker", "type": "User"},
    }


def test_transition_first_sight_emits() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    fingerprint = UnlinkedPrFingerprint(
        mergeable="MERGEABLE", merge_state_status="CLEAN", head_sha="sha-1"
    )

    new_marker, event_extra = compute_unlinked_pr_transition(None, fingerprint, now=now)

    assert event_extra is not None
    assert event_extra["previous_state"] is None
    assert event_extra["observed_days"] == 0.0
    assert new_marker["first_seen_at"] == now.isoformat()
    assert new_marker["last_fingerprint"] == fingerprint.as_dict()


def test_transition_unchanged_does_not_emit() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    fingerprint = UnlinkedPrFingerprint(
        mergeable="MERGEABLE", merge_state_status="CLEAN", head_sha="sha-1"
    )
    marker, _ = compute_unlinked_pr_transition(None, fingerprint, now=now)

    later = datetime(2026, 9, 22, tzinfo=UTC)
    unchanged_marker, event_extra = compute_unlinked_pr_transition(marker, fingerprint, now=later)

    assert event_extra is None
    assert unchanged_marker == marker


def test_transition_state_change_reemits_and_preserves_first_seen() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    fingerprint = UnlinkedPrFingerprint(
        mergeable="MERGEABLE", merge_state_status="CLEAN", head_sha="sha-1"
    )
    marker, _ = compute_unlinked_pr_transition(None, fingerprint, now=now)

    later = datetime(2026, 9, 24, tzinfo=UTC)
    new_fingerprint = UnlinkedPrFingerprint(
        mergeable="MERGEABLE", merge_state_status="CLEAN", head_sha="sha-2"
    )
    new_marker, event_extra = compute_unlinked_pr_transition(marker, new_fingerprint, now=later)

    assert event_extra is not None
    assert event_extra["previous_state"] == fingerprint.as_dict()
    assert event_extra["observed_days"] == 3.0
    assert new_marker["first_seen_at"] == now.isoformat()
    assert new_marker["last_fingerprint"] == new_fingerprint.as_dict()


def test_transition_unknown_mergeable_window_does_not_reemit() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    settled = UnlinkedPrFingerprint(
        mergeable="MERGEABLE", merge_state_status="CLEAN", head_sha="sha-1"
    )
    marker, _ = compute_unlinked_pr_transition(None, settled, now=now)

    unknown = UnlinkedPrFingerprint(
        mergeable="UNKNOWN", merge_state_status="UNKNOWN", head_sha="sha-1"
    )
    later = datetime(2026, 9, 21, 0, 5, tzinfo=UTC)
    unchanged_marker, event_extra = compute_unlinked_pr_transition(marker, unknown, now=later)

    assert event_extra is None
    assert unchanged_marker == marker
    assert unchanged_marker["last_fingerprint"] == settled.as_dict()


def test_transition_head_sha_change_is_always_real_even_when_unsettled() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    settled = UnlinkedPrFingerprint(
        mergeable="MERGEABLE", merge_state_status="CLEAN", head_sha="sha-1"
    )
    marker, _ = compute_unlinked_pr_transition(None, settled, now=now)

    new_commit_unsettled = UnlinkedPrFingerprint(
        mergeable="UNKNOWN", merge_state_status="UNKNOWN", head_sha="sha-2"
    )
    later = datetime(2026, 9, 22, tzinfo=UTC)
    new_marker, event_extra = compute_unlinked_pr_transition(
        marker, new_commit_unsettled, now=later
    )

    assert event_extra is not None
    assert new_marker["last_fingerprint"]["head_sha"] == "sha-2"


def test_summarize_unlinked_prs_respects_branch_issue_validator() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    stale_branch_pr: dict[str, Any] = {
        "number": 950,
        "title": "Unrelated change",
        "url": "https://example.test/pull/950",
        "headRefName": "agent/issue-709-old-fix",
        "baseRefName": "main",
        "headRefOid": "sha-950",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "body": "No closing keyword here.",
        "isCrossRepository": False,
        "author": {"login": "some-worker", "type": "User"},
    }

    unvalidated = summarize_unlinked_prs(
        [stale_branch_pr], {}, branch_prefix="agent/issue", now=now
    )
    assert unvalidated == []

    validated = summarize_unlinked_prs(
        [stale_branch_pr],
        {},
        branch_prefix="agent/issue",
        now=now,
        branch_issue_validator=lambda n: False,
    )
    assert [entry["pr_number"] for entry in validated] == [950]


def test_pr_unlinked_skipped_registered_as_warning() -> None:
    assert _LEVEL_BY_KIND[UNLINKED_PR_SKIPPED_EVENT_KIND] == "warning"


def test_unlinked_pr_emits_event_on_first_pass(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    result = app.loop(limit=0)

    assert result.ok is True
    events = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["pr_number"] == 900
    assert payload["author"] == "dependabot"
    assert payload["is_bot"] is True
    assert payload["previous_state"] is None
    assert events[0]["level"] == "warning"

    state = load_state(app.paths.state_file)
    marker = state["prs"]["900"][UNLINKED_PR_NOTICE_KEY]
    assert marker["last_fingerprint"] == {
        "mergeable": "MERGEABLE",
        "merge_state_status": "CLEAN",
        "head_sha": "sha-900",
    }


def test_unlinked_pr_unchanged_second_pass_does_not_reemit(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)
    result2 = app.loop(limit=0)

    assert result2.ok is True
    events = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert len(events) == 1


def test_unlinked_pr_state_change_reemits(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_dependabot_pr(head_sha="sha-900")]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)

    fake_gh.prs = [_dependabot_pr(head_sha="sha-901")]
    app.loop(limit=0)

    events = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert len(events) == 2
    assert events[0]["payload"]["head_sha"] == "sha-900"
    assert events[1]["payload"]["head_sha"] == "sha-901"
    assert events[1]["payload"]["previous_state"] == {
        "mergeable": "MERGEABLE",
        "merge_state_status": "CLEAN",
        "head_sha": "sha-900",
    }


def test_linked_pr_never_gets_unlinked_marker_or_event(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = [{"number": 123, "title": "Fix search", "state": "OPEN", "labels": []}]
    fake_gh.prs = [_linked_pr()]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)

    events = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert events == []
    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY not in (state["prs"].get("456") or {})


def test_unlinked_pr_flap_between_mergeable_and_unknown_emits_once(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    app = _make_app(tmp_path, fake_gh)

    sequence = ["MERGEABLE", "UNKNOWN", "MERGEABLE", "UNKNOWN", "MERGEABLE"]
    for mergeable in sequence:
        merge_state = "CLEAN" if mergeable == "MERGEABLE" else "UNKNOWN"
        fake_gh.prs = [_dependabot_pr(mergeable=mergeable, merge_state_status=merge_state)]
        result = app.loop(limit=0)
        assert result.ok is True

    events = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert len(events) == 1


def test_state_lock_busy_recording_unlinked_skip_does_not_abort_pass(
    tmp_path: Path, monkeypatch: Any
) -> None:
    real_wf = github_ops_unlinked_prs._wf

    class _FaultyWf:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_wf, name)

        @staticmethod
        def state_lock(_path: Path) -> Any:
            raise StateLockBusy("locked for test")

    monkeypatch.setattr(github_ops_unlinked_prs, "_wf", _FaultyWf())

    fake_gh = FakeGitHub()
    fake_gh.issues = [{"number": 123, "title": "Fix search", "state": "OPEN", "labels": []}]
    fake_gh.prs = [_linked_pr(), _dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    result = app.loop(limit=0)

    assert result.ok is True
    assert result.data.get("state_lock_busy") is not True
    assert result.data.get("pass_skipped") is not True
    assert result.data["open_tracked_prs"] == 1
    events = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert events == []


def test_dry_run_pass_does_not_persist_marker_and_real_pass_still_emits(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_dependabot_pr()]

    dry_app = _make_app(tmp_path, fake_gh, dry_run=True)
    dry_result = dry_app.loop(limit=0)
    assert dry_result.ok is True

    real_app = _make_app(tmp_path, fake_gh, dry_run=False)
    real_result = real_app.loop(limit=0)
    assert real_result.ok is True

    events = query_events(real_app.paths.state_file, kind="pr_unlinked_skipped")
    assert len(events) == 1
    assert events[0]["payload"]["previous_state"] is None


def test_status_surfaces_unlinked_prs(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = [{"number": 123, "title": "Fix search", "state": "OPEN", "labels": []}]
    fake_gh.prs = [_linked_pr(), _dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)

    result = app.status(use_cache=False)

    assert result.data["unlinked_pr_count"] == 1
    assert [entry["pr_number"] for entry in result.data["unlinked_prs"]] == [900]
    assert result.data["unlinked_prs"][0]["author"] == "dependabot"
    assert result.data["unlinked_prs"][0]["is_bot"] is True
    assert [entry["number"] for entry in result.data["prs"]] == [456]


def test_status_stale_branch_pr_appears_in_unlinked_not_linked(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    stale_branch_pr: dict[str, Any] = {
        "number": 950,
        "title": "Unrelated change",
        "url": "https://example.test/pull/950",
        "headRefName": "agent/issue-709-old-fix",
        "baseRefName": "main",
        "headRefOid": "sha-950",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "body": "No closing keyword here.",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
        "author": {"login": "some-worker", "type": "User"},
    }
    fake_gh.prs = [stale_branch_pr]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)
    result = app.status(use_cache=False)

    assert [entry["number"] for entry in result.data["prs"]] == []
    assert [entry["pr_number"] for entry in result.data["unlinked_prs"]] == [950]


def test_summarize_unlinked_prs_reads_state_without_mutating_it() -> None:
    now = datetime(2026, 9, 21, tzinfo=UTC)
    prs = [_dependabot_pr(), _linked_pr()]
    state_prs: dict[str, Any] = {
        "900": {
            UNLINKED_PR_NOTICE_KEY: {
                "first_seen_at": "2026-09-18T00:00:00+00:00",
                "last_fingerprint": {
                    "mergeable": "MERGEABLE",
                    "merge_state_status": "CLEAN",
                    "head_sha": "sha-900",
                },
                "last_emitted_at": "2026-09-18T00:00:00+00:00",
            }
        }
    }
    original = copy.deepcopy(state_prs)

    summary = summarize_unlinked_prs(prs, state_prs, branch_prefix="agent/issue", now=now)

    assert state_prs == original
    assert [entry["pr_number"] for entry in summary] == [900]
    assert summary[0]["first_seen_at"] == "2026-09-18T00:00:00+00:00"
    assert summary[0]["observed_days"] == 3.0
