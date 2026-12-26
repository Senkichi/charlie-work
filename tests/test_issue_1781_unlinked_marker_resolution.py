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
    UNLINKED_PR_RESOLVED_EVENT_KIND,
    compute_unlinked_pr_resolutions,
)
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp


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
    head_sha: str | None = None,
    body: str = "Bumps requests from 2.28.0 to 2.31.0.",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": "Bump requests from 2.28.0 to 2.31.0",
        "url": f"https://example.test/pull/{number}",
        "headRefName": "dependabot/pip/requests-2.31.0",
        "baseRefName": "main",
        "headRefOid": head_sha or f"sha-{number}",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "body": body,
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
        "author": {"login": "dependabot", "type": "Bot"},
    }


def _issue(number: int = 123) -> dict[str, Any]:
    return {
        "number": number,
        "title": "Fix search",
        "state": "OPEN",
        "labels": [{"name": OrchestratorConfig().labels.ready}],
    }


def _marker(pr_number: int, first_seen_at: str) -> dict[str, Any]:
    return {
        "first_seen_at": first_seen_at,
        "last_fingerprint": {
            "mergeable": "MERGEABLE",
            "merge_state_status": "CLEAN",
            "head_sha": f"sha-{pr_number}",
        },
        "last_emitted_at": first_seen_at,
    }


def test_resolutions_returns_only_linked_prs_with_markers() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    state_prs: dict[str, Any] = {
        "900": {UNLINKED_PR_NOTICE_KEY: _marker(900, "2026-09-18T00:00:00+00:00")},
        "901": {UNLINKED_PR_NOTICE_KEY: _marker(901, "2026-09-18T00:00:00+00:00")},
        "902": {"decision": "approved"},
    }
    linked = {901: 55, 902: 56, 903: 57}
    original = copy.deepcopy(state_prs)

    resolutions = compute_unlinked_pr_resolutions(state_prs, linked, now=now)

    assert [r["pr_number"] for r in resolutions] == [901]
    assert resolutions[0]["issue_number"] == 55
    assert resolutions[0]["first_seen_at"] == "2026-09-18T00:00:00+00:00"
    assert resolutions[0]["observed_days"] == 4.0
    assert state_prs == original


def test_resolutions_empty_when_nothing_linked() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    state_prs = {"900": {UNLINKED_PR_NOTICE_KEY: _marker(900, "2026-09-18T00:00:00+00:00")}}

    assert compute_unlinked_pr_resolutions(state_prs, {}, now=now) == []


def test_resolutions_sorted_by_pr_number() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    ts = "2026-09-20T00:00:00+00:00"
    state_prs = {str(n): {UNLINKED_PR_NOTICE_KEY: _marker(n, ts)} for n in (910, 905, 907)}
    linked = {910: 1, 905: 2, 907: 3}

    resolutions = compute_unlinked_pr_resolutions(state_prs, linked, now=now)

    assert [r["pr_number"] for r in resolutions] == [905, 907, 910]


def test_resolutions_tolerates_non_dict_marker() -> None:
    now = datetime(2026, 9, 22, tzinfo=UTC)
    state_prs = {"900": {UNLINKED_PR_NOTICE_KEY: "not-a-dict"}}

    resolutions = compute_unlinked_pr_resolutions(state_prs, {900: 7}, now=now)

    assert [r["pr_number"] for r in resolutions] == [900]
    assert resolutions[0]["first_seen_at"] is None
    assert resolutions[0]["observed_days"] is None


def test_pr_unlinked_resolved_registered_as_info() -> None:
    assert _LEVEL_BY_KIND[UNLINKED_PR_RESOLVED_EVENT_KIND] == "info"


def test_resolution_evicts_marker_and_emits_resolved_event_once(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = [_issue()]
    fake_gh.prs = [_dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    result1 = app.loop(limit=0)
    assert result1.ok is True
    state = load_state(app.paths.state_file)
    marker = state["prs"]["900"][UNLINKED_PR_NOTICE_KEY]
    first_seen_at = marker["first_seen_at"]

    fake_gh.prs = [_dependabot_pr(body="Bumps requests.\n\nCloses #123")]
    result2 = app.loop(limit=0)
    assert result2.ok is True

    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY not in (state["prs"].get("900") or {})

    events = query_events(app.paths.state_file, kind="pr_unlinked_resolved")
    assert len(events) == 1
    assert events[0]["level"] == "info"
    payload = events[0]["payload"]
    assert payload["pr_number"] == 900
    assert payload["issue_number"] == 123
    assert payload["first_seen_at"] == first_seen_at
    assert payload["observed_days"] == 0.0

    result3 = app.loop(limit=0)
    assert result3.ok is True
    assert len(query_events(app.paths.state_file, kind="pr_unlinked_resolved")) == 1
    assert len(query_events(app.paths.state_file, kind="pr_unlinked_skipped")) == 1


def test_resolution_leaves_other_unlinked_markers_untouched(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = [_issue()]
    fake_gh.prs = [_dependabot_pr(900), _dependabot_pr(901)]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)
    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY in state["prs"]["900"]
    assert UNLINKED_PR_NOTICE_KEY in state["prs"]["901"]

    fake_gh.prs = [_dependabot_pr(900, body="Bumps.\n\nCloses #123"), _dependabot_pr(901)]
    result = app.loop(limit=0)
    assert result.ok is True

    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY not in (state["prs"].get("900") or {})
    assert UNLINKED_PR_NOTICE_KEY in state["prs"]["901"]

    resolved = query_events(app.paths.state_file, kind="pr_unlinked_resolved")
    assert [e["payload"]["pr_number"] for e in resolved] == [900]
    skipped = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert len([e for e in skipped if e["payload"]["pr_number"] == 901]) == 1


def test_reunlinked_pr_restarts_marker_lifecycle(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = [_issue()]
    fake_gh.prs = [_dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)
    fake_gh.prs = [_dependabot_pr(body="Bumps.\n\nCloses #123")]
    app.loop(limit=0)
    fake_gh.prs = [_dependabot_pr()]
    result = app.loop(limit=0)
    assert result.ok is True

    skipped = query_events(app.paths.state_file, kind="pr_unlinked_skipped")
    assert len(skipped) == 2
    assert skipped[1]["payload"]["previous_state"] is None
    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY in state["prs"]["900"]


def test_marker_for_pr_leaving_open_list_remains_orphaned(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)

    app.loop(limit=0)
    fake_gh.prs = []
    result = app.loop(limit=0)
    assert result.ok is True

    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY in state["prs"]["900"]
    assert query_events(app.paths.state_file, kind="pr_unlinked_resolved") == []


def test_dry_run_does_not_evict_marker_or_emit(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = [_issue()]
    fake_gh.prs = [_dependabot_pr()]
    app = _make_app(tmp_path, fake_gh)
    app.loop(limit=0)

    fake_gh.prs = [_dependabot_pr(body="Bumps.\n\nCloses #123")]

    dry_app = _make_app(tmp_path, fake_gh, dry_run=True)
    assert dry_app.loop(limit=0).ok is True
    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY in state["prs"]["900"]
    assert query_events(app.paths.state_file, kind="pr_unlinked_resolved") == []

    real_app = _make_app(tmp_path, fake_gh)
    assert real_app.loop(limit=0).ok is True
    state = load_state(app.paths.state_file)
    assert UNLINKED_PR_NOTICE_KEY not in (state["prs"].get("900") or {})
    assert len(query_events(app.paths.state_file, kind="pr_unlinked_resolved")) == 1
