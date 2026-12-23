from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from _fakes_github import FakeGitHub
from _review_fixtures import _dispatch_reviews_app, _write_review_packet, _review_queue_app
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_review_queue_includes_missing_pending_and_stale_decisions(
    tmp_path: Path,
) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10: missing decision",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 200,
            "title": "Fix #20: pending decision",
            "url": "https://example.test/pull/200",
            "headRefName": "agent/issue-20-fix",
            "baseRefName": "main",
            "headRefOid": "sha-200",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #20",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 300,
            "title": "Fix #30: stale request_changes",
            "url": "https://example.test/pull/300",
            "headRefName": "agent/issue-30-fix",
            "baseRefName": "main",
            "headRefOid": "sha-300-new",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #30",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 400,
            "title": "Fix #40: approved on current head",
            "url": "https://example.test/pull/400",
            "headRefName": "agent/issue-40-fix",
            "baseRefName": "main",
            "headRefOid": "sha-400",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #40",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 500,
            "title": "Fix #50: stale packet",
            "url": "https://example.test/pull/500",
            "headRefName": "agent/issue-50-fix",
            "baseRefName": "main",
            "headRefOid": "sha-500-new",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #50",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
        {
            "number": 600,
            "title": "No linked issue",
            "url": "https://example.test/pull/600",
            "headRefName": "feature/unlinked",
            "baseRefName": "main",
            "headRefOid": "sha-600",
            "mergeStateStatus": "CLEAN",
            "body": "Some feature",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _review_queue_app(tmp_path, prs=prs)

    _write_review_packet(tmp_path, 100, "sha-100")
    _write_review_packet(tmp_path, 200, "sha-200", {"decision": "pending"})
    _write_review_packet(
        tmp_path,
        300,
        "sha-300-new",
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-300-old",
            "summary": "some prior finding that needs a rework brief",
        },
    )
    _write_review_packet(
        tmp_path,
        400,
        "sha-400",
        {"decision": "approved", "reviewed_head_sha": "sha-400"},
    )
    _write_review_packet(tmp_path, 500, "sha-500-old")

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == [
        {
            "pr": 100,
            "issue": 10,
            "packet_head_sha": "sha-100",
            "decision": "missing",
            "reviewed_head_sha": None,
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        },
        {
            "pr": 200,
            "issue": 20,
            "packet_head_sha": "sha-200",
            "decision": "pending",
            "reviewed_head_sha": None,
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        },
        {
            "pr": 300,
            "issue": 30,
            "packet_head_sha": "sha-300-new",
            "decision": "stale",
            "reviewed_head_sha": "sha-300-old",
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        },
    ]


def test_review_queue_is_read_only(tmp_path: Path) -> None:
    app = _review_queue_app(tmp_path)
    _write_review_packet(tmp_path, 456, "sha-abc123")
    before_state = json.loads(app.paths.state_file.read_text(encoding="utf-8"))
    pr_json = (app.paths.prs / "pr-456" / "pr.json").read_text(encoding="utf-8")
    prompt = (app.paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")

    result = app.review_queue()

    assert result.ok is True
    after_state = json.loads(app.paths.state_file.read_text(encoding="utf-8"))
    assert after_state == before_state
    assert (app.paths.prs / "pr-456" / "pr.json").read_text(encoding="utf-8") == pr_json
    assert (app.paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8") == prompt


def test_review_queue_lists_pending_pr_regardless_of_dispatch_enabled(tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs, enabled=False)
    _write_review_packet(tmp_path, 100, "sha-100")

    result = app.review_queue()

    assert result.ok is True
    assert [c["pr"] for c in result.data["queue"]] == [100]


def test_review_queue_reroutes_stranded_request_changes_and_is_idempotent(
    tmp_path: Path,
) -> None:
    prs = [
        {
            "number": 693,
            "title": "Fix #649: some change",
            "url": "https://example.test/pull/693",
            "headRefName": "agent/issue-649-fix",
            "baseRefName": "main",
            "headRefOid": "sha-693",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #649",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _review_queue_app(tmp_path, prs=prs, dry_run=False)
    app.gh.issues = [
        {
            "number": 649,
            "title": "Fix search",
            "url": "https://example.test/issues/649",
            "body": "Search is broken",
            "labels": [],
            "state": "OPEN",
        }
    ]
    _write_review_packet(
        tmp_path,
        693,
        "sha-693",
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-693",
            "required_changes": [],
            "summary": (
                "The refactor drops the timeout guard added in #611; restore "
                "it before merging, otherwise a hung subprocess call blocks "
                "the orchestrator loop indefinitely."
            ),
            "escalated": False,
        },
    )
    state = load_state(app.paths.state_file)
    state["issues"]["649"] = {"number": 649, "status": "closed"}
    save_state(app.paths.state_file, state)

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []

    state_after = load_state(app.paths.state_file)
    assert state_after["issues"]["649"]["status"] == "rework_requested"
    assert state_after["prs"]["693"]["status"] == "rework_requested"
    assert any(
        e["kind"] == "stranded_request_changes_rework_requested" for e in state_after["events"]
    )
    prompt_path = app.paths.prs / "pr-693" / "rework-prompt.md"
    assert prompt_path.exists()
    assert (649, app.config.labels.needs_rework) in app.gh.labels_added

    events_before_second_pass = len(state_after["events"])
    labels_added_before_second_pass = list(app.gh.labels_added)

    result_2 = app.review_queue()

    assert result_2.ok is True
    assert result_2.data["queue"] == []
    state_final = load_state(app.paths.state_file)
    assert state_final["issues"]["649"]["status"] == "rework_requested"
    assert state_final["prs"]["693"]["status"] == "rework_requested"
    assert len(state_final["events"]) == events_before_second_pass
    assert app.gh.labels_added == labels_added_before_second_pass


def test_review_queue_does_not_reroute_stranded_request_changes_for_closed_issue(
    tmp_path: Path,
) -> None:
    pr_number = 1394
    issue_number = 1293
    head = "2ee42f8d"
    prs = [
        {
            "number": pr_number,
            "title": f"Fix #{issue_number}: some change",
            "url": f"https://example.test/pull/{pr_number}",
            "headRefName": f"agent/issue-{issue_number}-fix",
            "baseRefName": "main",
            "headRefOid": head,
            "mergeStateStatus": "CLEAN",
            "body": f"Closes #{issue_number}",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _review_queue_app(tmp_path, prs=prs, dry_run=False)
    app.gh.issues = [
        {
            "number": issue_number,
            "title": f"Issue {issue_number}",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "Some issue",
            "labels": [],
            "state": "CLOSED",
        }
    ]
    _write_review_packet(
        tmp_path,
        pr_number,
        head,
        {
            "decision": "request_changes",
            "reviewed_head_sha": head,
            "required_changes": [],
            "summary": "Real reviewer prose describing a real problem to fix.",
            "escalated": False,
        },
    )
    state = load_state(app.paths.state_file)
    state["issues"][str(issue_number)] = {"number": issue_number, "status": "closed"}
    save_state(app.paths.state_file, state)

    issue_view_calls: list[int] = []
    _original_issue_view = app.gh.issue_view

    def _counting_issue_view(number: int) -> Any:
        issue_view_calls.append(number)
        return _original_issue_view(number)

    app.gh.issue_view = _counting_issue_view  # type: ignore[method-assign]

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    assert issue_view_calls == [issue_number]

    state_after = load_state(app.paths.state_file)
    assert state_after["issues"][str(issue_number)]["status"] == "closed"
    assert state_after["prs"].get(str(pr_number), {}).get("status") != "rework_requested"
    assert state_after["issues"][str(issue_number)].get("stranded_skip_closed") is True
    prompt_path = app.paths.prs / f"pr-{pr_number}" / "rework-prompt.md"
    assert not prompt_path.exists()
    assert app.gh.labels_added == []

    skip_events = query_events(
        app.paths.state_file, kind="stranded_request_changes_skipped_issue_closed"
    )
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["pr_number"] == pr_number
    assert skip_events[0]["payload"]["issue_number"] == issue_number
    assert skip_events[0]["payload"]["head_sha"] == head

    rework_events = query_events(
        app.paths.state_file, kind="stranded_request_changes_rework_requested"
    )
    assert rework_events == []

    events_before_second_pass = len(
        query_events(app.paths.state_file, kind="stranded_request_changes_skipped_issue_closed")
    )

    result_2 = app.review_queue()

    assert result_2.ok is True
    assert result_2.data["queue"] == []
    assert issue_view_calls == [issue_number]
    skip_events_2 = query_events(
        app.paths.state_file, kind="stranded_request_changes_skipped_issue_closed"
    )
    assert len(skip_events_2) == events_before_second_pass
    state_final = load_state(app.paths.state_file)
    assert state_final["issues"][str(issue_number)]["status"] == "closed"
    assert state_final["prs"].get(str(pr_number), {}).get("status") != "rework_requested"


def test_review_queue_closed_issue_skip_converges_active_status_and_labels(
    tmp_path: Path,
) -> None:
    pr_number = 1395
    issue_number = 1294
    head = "3ff53f9e"
    active_label = "agent:in-progress"
    prs = [
        {
            "number": pr_number,
            "title": f"Fix #{issue_number}: another change",
            "url": f"https://example.test/pull/{pr_number}",
            "headRefName": f"agent/issue-{issue_number}-fix",
            "baseRefName": "main",
            "headRefOid": head,
            "mergeStateStatus": "CLEAN",
            "body": f"Closes #{issue_number}",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    fake_gh = FakeGitHub()
    fake_gh.prs = prs
    fake_gh.issues = [
        {
            "number": issue_number,
            "title": f"Issue {issue_number}",
            "url": f"https://example.test/issues/{issue_number}",
            "body": "Some issue",
            "labels": [{"name": active_label}],
            "state": "CLOSED",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=False)
    _write_review_packet(
        tmp_path,
        pr_number,
        head,
        {
            "decision": "request_changes",
            "reviewed_head_sha": head,
            "required_changes": [],
            "summary": "Real reviewer prose.",
            "escalated": False,
        },
    )
    state = load_state(app.paths.state_file)
    state["issues"][str(issue_number)] = {"number": issue_number, "status": "reviewing"}
    save_state(app.paths.state_file, state)

    issue_view_calls: list[int] = []
    _original_issue_view = app.gh.issue_view

    def _counting_issue_view(number: int) -> Any:
        issue_view_calls.append(number)
        return _original_issue_view(number)

    app.gh.issue_view = _counting_issue_view  # type: ignore[method-assign]

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    assert issue_view_calls == [issue_number]

    state_after = load_state(app.paths.state_file)
    assert state_after["issues"][str(issue_number)]["status"] == "closed"
    assert state_after["issues"][str(issue_number)].get("stranded_skip_closed") is True
    assert (issue_number, active_label) in app.gh.labels_removed
    assert state_after["prs"].get(str(pr_number), {}).get("status") != "rework_requested"
    prompt_path = app.paths.prs / f"pr-{pr_number}" / "rework-prompt.md"
    assert not prompt_path.exists()

    skip_events = query_events(
        app.paths.state_file, kind="stranded_request_changes_skipped_issue_closed"
    )
    assert len(skip_events) == 1

    labels_removed_before = list(app.gh.labels_removed)
    result_2 = app.review_queue()
    assert result_2.ok is True
    assert issue_view_calls == [issue_number]
    assert app.gh.labels_removed == labels_removed_before
    skip_events_2 = query_events(
        app.paths.state_file, kind="stranded_request_changes_skipped_issue_closed"
    )
    assert len(skip_events_2) == 1


def test_review_queue_does_not_reroute_escalated_request_changes(tmp_path: Path) -> None:
    prs = [
        {
            "number": 694,
            "title": "Fix #650: some other change",
            "url": "https://example.test/pull/694",
            "headRefName": "agent/issue-650-fix",
            "baseRefName": "main",
            "headRefOid": "sha-694",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #650",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        },
    ]
    app = _review_queue_app(tmp_path, prs=prs, dry_run=False)
    _write_review_packet(
        tmp_path,
        694,
        "sha-694",
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-694",
            "required_changes": [],
            "summary": "Real reviewer prose describing a real problem to fix.",
            "escalated": True,
        },
    )
    state = load_state(app.paths.state_file)
    state["issues"]["650"] = {"number": 650, "status": "closed"}
    save_state(app.paths.state_file, state)

    result = app.review_queue()

    assert result.data["queue"] == []
    state_after = load_state(app.paths.state_file)
    assert state_after["issues"]["650"]["status"] == "closed"
    prompt_path = app.paths.prs / "pr-694" / "rework-prompt.md"
    assert not prompt_path.exists()
    assert app.gh.labels_added == []
