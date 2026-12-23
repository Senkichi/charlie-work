from __future__ import annotations

import logging
from dataclasses import replace
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from typing import Any

import pytest
from _reconcile_fixtures import (
    FakeGitHub,
    _issue,
    _pr,
)
import charlie_work.reconcile as reconcile_module
from charlie_work.config import OrchestratorConfig
from charlie_work.host.fakes import FakeClock
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import (
    detect_drift,
    detect_mergequeue_wedged,
    _LIST_LIMIT as reconcile_list_limit,
)
from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    empty_state,
    is_claim_stale,
)
from charlie_work.workflow import OrchestratorApp


def test_detect_drift_makes_zero_mutating_calls() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress])],
    )
    state = empty_state()

    detect_drift(gh, state, config)

    assert gh.labels_added == []
    assert gh.labels_removed == []
    assert any(call[0] == "api" and "pulls?state=all" in call[1] for call in gh.run_calls)
    assert any(call[0] == "api" and "issues?state=all" in call[1] for call in gh.run_calls)


def test_detect_drift_finds_merged_outside_orchestrator() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1, "MERGED", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.in_progress, config.labels.reviewing])],
    )
    state = empty_state()
    state["prs"]["1"] = {"status": "reviewing"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "merged_outside_orchestrator"]
    assert len(matches) == 1
    item = matches[0]
    assert item.pr_number == 1
    assert item.issue_number == 10
    assert any("merged" in action for action in item.fix_actions)


def test_detect_drift_merged_but_state_already_correct_and_labels_clean_is_not_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1, "MERGED", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.done])],
    )
    state = empty_state()
    state["prs"]["1"] = {"status": "merged"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "merged_outside_orchestrator"] == []


def test_detect_drift_finds_closed_unmerged_pr_with_active_labels() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(2, "CLOSED", head_ref="agent/issue-20-x")],
        issues=[_issue(20, [config.labels.pr_open, config.labels.reviewing])],
    )
    state = empty_state()

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "closed_unmerged_pr_active_labels"]
    assert len(matches) == 1
    assert matches[0].issue_number == 20
    assert matches[0].pr_number == 2
    assert set(matches[0].fix_actions) == {
        f"remove label '{config.labels.pr_open}' from issue #20",
        f"remove label '{config.labels.reviewing}' from issue #20",
    }


def test_detect_drift_finds_state_pr_missing_on_github() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()
    state["prs"]["999"] = {"issue_number": 5, "status": "reviewing"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "state_pr_missing_on_github"]
    assert len(matches) == 1
    assert matches[0].pr_number == 999
    assert matches[0].issue_number == 5


def test_detect_drift_pr_list_paginated_finds_state_pr_missing_on_github(
    caplog,
) -> None:
    caplog.set_level(logging.WARNING)
    config = OrchestratorConfig()
    prs = [_pr(i, "OPEN") for i in range(1, reconcile_list_limit + 101)]
    gh = FakeGitHub(prs=prs, issues=[])
    state = empty_state()
    state["prs"]["999"] = {"issue_number": 5, "status": "reviewing"}

    drift = detect_drift(gh, state, config)

    missing = [item for item in drift if item.kind == "state_pr_missing_on_github"]
    assert len(missing) == 1
    assert missing[0].pr_number == 999
    assert not any(item.kind == "snapshot_truncated" and "PR" in item.detail for item in drift)
    assert "incomplete" not in caplog.text.lower()


def test_detect_drift_issue_list_paginated_finalizes_out_of_window_closed_issue(
    caplog,
) -> None:
    caplog.set_level(logging.WARNING)
    config = OrchestratorConfig()
    closed_issue_number = reconcile_list_limit + 100
    issues = [_issue(i, [config.labels.ready]) for i in range(1, closed_issue_number)]
    issues.append(_issue(closed_issue_number, [config.labels.in_progress], state="CLOSED"))
    gh = FakeGitHub(prs=[], issues=issues)
    state = empty_state()
    state["issues"][str(closed_issue_number)] = {
        "number": closed_issue_number,
        "status": "dispatched",
    }

    drift = detect_drift(gh, state, config)

    closed_items = [item for item in drift if item.kind == "state_active_status_issue_closed"]
    assert len(closed_items) == 1
    assert closed_items[0].issue_number == closed_issue_number
    assert not any(item.kind == "snapshot_truncated" and "Issue" in item.detail for item in drift)
    assert "truncated" not in caplog.text.lower()


def test_detect_drift_finds_issue_active_label_no_open_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(30, [config.labels.in_progress])])
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    if sessions_dir.exists():
        import shutil

        shutil.rmtree(sessions_dir.parent.parent.parent)

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "issue_active_label_no_open_pr"]
    assert len(matches) >= 1
    assert matches[0].issue_number == 30
    assert matches[0].fix_actions == (
        f"remove label '{config.labels.in_progress}' from issue #30",
        f"add label '{config.labels.ready}' to issue #30",
    )
    assert matches[0].remove_labels == (config.labels.in_progress,)
    assert matches[0].add_labels == (config.labels.ready,)


def test_detect_drift_issue_active_label_with_open_pr_is_not_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
        issues=[_issue(30, [config.labels.pr_open])],
    )
    state = empty_state()

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "issue_active_label_no_open_pr"] == []
    assert [item for item in drift if item.kind == "issue_active_label_with_open_pr"] == []


def test_detect_drift_finds_issue_active_label_with_open_pr() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
        issues=[_issue(30, [config.labels.needs_rework])],
    )
    state = empty_state()

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "issue_active_label_with_open_pr"]
    assert len(matches) == 1
    assert matches[0].issue_number == 30
    assert matches[0].pr_number == 3
    assert matches[0].remove_labels == (config.labels.needs_rework,)
    assert matches[0].add_labels == (config.labels.pr_open,)
    assert matches[0].fix_actions == (
        f"remove label '{config.labels.needs_rework}' from issue #30",
        f"add label '{config.labels.pr_open}' to issue #30",
        f"set state issues[30].status = {PASSIVE_OPEN_STATUS!r}",
    )


def test_detect_drift_skips_issue_whose_status_corroborates_the_label() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
        issues=[_issue(30, [config.labels.needs_rework])],
    )
    state = empty_state()
    state["issues"]["30"] = {"number": 30, "status": "rework_requested"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "issue_active_label_with_open_pr"] == []


def test_detect_drift_still_heals_stale_active_label_after_failed_dispatch() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(3, "OPEN", head_ref="agent/issue-30-x")],
        issues=[_issue(30, [config.labels.needs_rework])],
    )
    state = empty_state()
    state["issues"]["30"] = {"number": 30, "status": "dispatch_failed"}

    matches = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "issue_active_label_with_open_pr"
    ]

    assert len(matches) == 1
    assert matches[0].issue_number == 30
    assert matches[0].new_status == PASSIVE_OPEN_STATUS


def test_detect_drift_finds_done_label_with_active_labels(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(40, [config.labels.done, config.labels.reviewing])],
    )
    state = empty_state()

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    if sessions_dir.exists():
        import shutil

        shutil.rmtree(sessions_dir.parent.parent.parent)

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "done_label_with_active_labels"]
    assert len(matches) >= 1
    assert matches[0].issue_number == 40
    assert matches[0].fix_actions == (f"remove label '{config.labels.reviewing}' from issue #40",)
    assert matches[0].remove_labels == (config.labels.reviewing,)


def test_detect_drift_finds_terminal_state_stale_via_terminal_since(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(894, [config.labels.human_needed])])
    state = empty_state()
    now = datetime(2026, 1, 10, tzinfo=UTC)
    state["issues"]["894"] = {
        "number": 894,
        "status": "escalated",
        "terminal_since": "2026-01-05T00:00:00Z",
    }

    drift = detect_drift(gh, state, config, now=now)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 894
    assert "5.0 day" in matches[0].detail
    assert matches[0].fix_actions == ()


def test_detect_drift_finds_terminal_state_stale_for_operator_queue(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(894, [config.labels.operator_queue])])
    state = empty_state()
    now = datetime(2026, 1, 10, tzinfo=UTC)
    state["issues"]["894"] = {
        "number": 894,
        "status": "escalated",
        "reason_class": "mechanical",
        "terminal_since": "2026-01-05T00:00:00Z",
    }

    drift = detect_drift(gh, state, config, now=now)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 894
    assert "5.0 day" in matches[0].detail
    assert config.labels.operator_queue in matches[0].detail
    assert config.labels.human_needed not in matches[0].detail
    assert matches[0].fix_actions == ()


def test_detect_drift_terminal_state_stale_not_yet_due(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(895, [config.labels.human_needed])])
    state = empty_state()
    now = datetime(2026, 1, 10, 1, 0, 0, tzinfo=UTC)
    state["issues"]["895"] = {
        "number": 895,
        "status": "escalated",
        "terminal_since": "2026-01-10T00:00:00Z",
    }

    drift = detect_drift(gh, state, config, now=now)

    assert [item for item in drift if item.kind == "terminal_state_stale"] == []


def test_detect_drift_terminal_state_stale_legacy_escalation_via_events_db(
    tmp_path: Path,
) -> None:
    from charlie_work.instrumentation import log_event

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(894, [config.labels.human_needed])])
    state = empty_state()
    state["issues"]["894"] = {"number": 894, "status": "escalated"}

    state_path = tmp_path / ".var" / "charlie-work" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    log_event(state_path, "session_failed_escalated", {"issue_number": 894}, repo="test-repo")

    now = datetime.now(UTC) + timedelta(days=5)
    drift = detect_drift(gh, state, config, state_path=state_path, now=now)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 894
    assert "never observed" not in matches[0].detail
    assert "4." in matches[0].detail or "5." in matches[0].detail


def test_detect_drift_terminal_state_stale_events_db_ignores_non_escalation_kinds(
    tmp_path: Path,
) -> None:
    from charlie_work.instrumentation import log_event

    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(898, [config.labels.human_needed])])
    state = empty_state()
    state["issues"]["898"] = {"number": 898, "status": "escalated"}

    state_path = tmp_path / ".var" / "charlie-work" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    log_event(state_path, "dispatch", {"issue_number": 898}, repo="test-repo")

    drift = detect_drift(gh, state, config, state_path=state_path)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 898
    assert "never observed" in matches[0].detail


def test_detect_drift_terminal_state_stale_never_observed_without_any_timestamp(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(896, [config.labels.human_needed])])
    state = empty_state()
    state["issues"]["896"] = {"number": 896, "status": "escalated"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 896
    assert "never observed" in matches[0].detail


def test_detect_drift_terminal_state_stale_ignores_done_label() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(897, [config.labels.done])])
    state = empty_state()

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "terminal_state_stale"] == []


def test_detect_drift_finds_state_active_status_issue_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(259, [config.labels.done], state="CLOSED")],
    )
    state = empty_state()
    state["issues"]["259"] = {"number": 259, "status": "dispatched"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "state_active_status_issue_closed"]
    assert len(matches) == 1
    assert matches[0].issue_number == 259
    assert matches[0].fix_actions == ("set state issues[259].status = 'closed'",)


def test_detect_drift_state_active_status_issue_closed_removes_active_labels() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(259, [config.labels.in_progress], state="CLOSED")],
    )
    state = empty_state()
    state["issues"]["259"] = {"number": 259, "status": "dispatched"}

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "state_active_status_issue_closed"]
    assert len(matches) == 1
    assert matches[0].remove_labels == (config.labels.in_progress,)
    assert f"remove label '{config.labels.in_progress}' from issue #259" in matches[0].fix_actions


def test_detect_drift_surfaces_stale_dispatch_pending_claims() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()

    original_is_claim_stale = is_claim_stale

    def _mock_is_claim_stale(claim_timestamp: str | None) -> bool:
        if claim_timestamp == "2020-01-01T00:00:00+00:00":
            return True
        return original_is_claim_stale(claim_timestamp)

    import charlie_work.reconcile as reconcile_module

    original_reconcile_is_claim_stale = reconcile_module.is_claim_stale
    reconcile_module.is_claim_stale = _mock_is_claim_stale

    try:
        state["issues"]["123"] = {
            "number": 123,
            "status": "dispatch_pending",
            "dispatch_pending_at": "2020-01-01T00:00:00+00:00",
        }

        drift = detect_drift(gh, state, config)

        stale_claim_drift = [d for d in drift if d.kind == "stale_dispatch_pending_claim"]
        assert len(stale_claim_drift) == 1
        assert stale_claim_drift[0].issue_number == 123
        assert "stale dispatch_pending claim" in stale_claim_drift[0].detail
    finally:
        reconcile_module.is_claim_stale = original_reconcile_is_claim_stale


def test_detect_drift_reads_the_host_clock_when_now_is_not_injected(fake_host: Any) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(894, [config.labels.human_needed])])
    state = empty_state()
    state["issues"]["894"] = {
        "number": 894,
        "status": "escalated",
        "terminal_since": "2026-01-05T00:00:00Z",
    }
    fake_host(clock=FakeClock(start=datetime(2026, 1, 10, tzinfo=UTC)))

    drift = detect_drift(gh, state, config)

    matches = [item for item in drift if item.kind == "terminal_state_stale"]
    assert len(matches) == 1
    assert matches[0].issue_number == 894
    assert "5.0 day" in matches[0].detail


def test_detect_mergequeue_wedged_uses_the_injected_now() -> None:
    config = replace(
        OrchestratorConfig(),
        auto_merge=replace(
            OrchestratorConfig().auto_merge,
            mergequeue_label="mergequeue",
            mergequeue_wedge_hours=24.0,
        ),
    )
    pr = {
        **_pr(1751, "OPEN"),
        "headRefOid": "sha-frozen",
        "labels": [{"name": "mergequeue"}],
    }
    gh = FakeGitHub(prs=[pr], issues=[])
    state = empty_state()
    state["prs"]["1751"] = {
        "mergequeue_since": "2026-01-01T00:00:00+00:00",
        "mergequeue_head_sha": "sha-frozen",
        "status": "mergequeue",
    }

    wedged = detect_mergequeue_wedged(gh, config, state, now=datetime(2026, 1, 2, 4, tzinfo=UTC))
    not_wedged = detect_mergequeue_wedged(
        gh, config, state, now=datetime(2026, 1, 1, 2, tzinfo=UTC)
    )

    assert len(wedged) == 1
    assert wedged[0].kind == "mergequeue_wedged"
    assert wedged[0].pr_number == 1751
    assert not_wedged == []


def test_reconcile_round_passes_one_clock_sample_to_both_detectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host: Any
) -> None:
    clock = FakeClock(start=datetime(2026, 1, 10, tzinfo=UTC))
    fake_host(clock=clock)
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    recorded: dict[str, datetime | None] = {}
    original_detect_drift = reconcile_module.detect_drift
    original_detect_mergequeue_wedged = reconcile_module.detect_mergequeue_wedged

    def recording_detect_drift(*args: Any, **kwargs: Any) -> Any:
        recorded["detect_drift"] = kwargs["now"]
        return original_detect_drift(*args, **kwargs)

    def recording_detect_mergequeue_wedged(*args: Any, **kwargs: Any) -> Any:
        recorded["detect_mergequeue_wedged"] = kwargs["now"]
        return original_detect_mergequeue_wedged(*args, **kwargs)

    monkeypatch.setattr(reconcile_module, "detect_drift", recording_detect_drift)
    monkeypatch.setattr(
        reconcile_module, "detect_mergequeue_wedged", recording_detect_mergequeue_wedged
    )

    result = app.reconcile(fix=False)

    assert result.ok is True
    assert recorded["detect_drift"] == clock.now()
    assert recorded["detect_mergequeue_wedged"] == clock.now()
