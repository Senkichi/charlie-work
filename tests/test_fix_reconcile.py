from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from charlie_work.config import AutoMergeConfig, OrchestratorConfig
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.reconcile import (
    apply_fixes,
    detect_aviator_stale_blocked,
    detect_drift,
    detect_mergequeue_not_approved,
    detect_mergequeue_wedged,
)
from charlie_work.state import (
    ORCHESTRATOR_OWNED_ISSUE_STATUSES,
    PASSIVE_OPEN_STATUS,
    empty_state,
    load_state,
    save_state,
)
from charlie_work.workflow import _detect_and_handle_stalled_reviews
from charlie_work.write_gate import WriteGate

from _reconcile_fixtures import FakeGitHub, _issue, _pr, _write_local_issue


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def test_orphan_no_active_label_with_open_pr_is_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "ready"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    assert len(issue_40_items) == 1
    item = issue_40_items[0]
    assert item.kind == "issue_active_label_with_open_pr"
    assert item.pr_number == 50
    assert item.remove_labels == ()
    assert item.add_labels == (config.labels.pr_open,)
    assert item.new_status == PASSIVE_OPEN_STATUS


def test_orphan_no_active_label_with_open_pr_gets_label_and_status_repaired() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "ready"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "issue_active_label_with_open_pr"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)

    assert (40, config.labels.pr_open) in gh.labels_added
    assert gh.labels_removed == []
    assert new_state["issues"]["40"]["status"] == PASSIVE_OPEN_STATUS


def test_corrupt_stub_status_normalized_on_closed_issue() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(361, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["361"] = {"merge_alert": "OK"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].issue_number == 361
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["361"]["status"] == "closed"
    assert new_state["issues"]["361"]["merge_alert"] == "OK"


def test_closed_issue_with_invalid_status_gets_closed() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(374, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["374"] = {
        "number": 374,
        "status": "ready",
        "title": "some cached title",
    }

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["374"]["status"] == "closed"
    assert new_state["issues"]["374"]["title"] == "some cached title"


def test_reopened_issue_with_closed_state_status_and_open_pr_is_rederived() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(693, "OPEN", head_ref="agent/issue-649-x")],
        issues=[_issue(649, [config.labels.pr_open], state="OPEN")],
    )
    state = empty_state()
    state["issues"]["649"] = {"number": 649, "status": "closed"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].issue_number == 649
    assert drift[0].new_status == PASSIVE_OPEN_STATUS

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["649"]["status"] == PASSIVE_OPEN_STATUS


def test_both_closed_issue_is_unchanged_and_costs_no_extra_github_call() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(900, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["900"] = {"number": 900, "status": "closed"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.issue_number == 900] == []
    assert len(gh.run_calls) == 2


def test_closed_status_with_issue_absent_from_snapshot_emits_no_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])
    state = empty_state()
    state["issues"]["950"] = {"number": 950, "status": "closed"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert drift == []


@pytest.mark.parametrize("owned_status", sorted(ORCHESTRATOR_OWNED_ISSUE_STATUSES))
def test_orchestrator_owned_status_keeps_skip_behavior_on_closed_issue(
    owned_status: str,
) -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(950, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["950"] = {"number": 950, "status": owned_status}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "issue_status_normalized" and item.issue_number == 950
    ]
    assert drift == [], f"status {owned_status!r} was incorrectly re-normalized"


def test_pr_status_normalized_when_tracked_pr_missing_status() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(60, "OPEN", head_ref="agent/issue-45-x")],
        issues=[_issue(45, [config.labels.pr_open])],
    )
    state = empty_state()
    state["prs"]["60"] = {"issue_number": 45}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "pr_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].pr_number == 60
    assert drift[0].new_status == PASSIVE_OPEN_STATUS

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["prs"]["60"]["status"] == PASSIVE_OPEN_STATUS
    assert new_state["prs"]["60"]["issue_number"] == 45


def test_pr_status_normalization_does_not_trip_stalled_review_sweep(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    reviews_dir = resolved_layout(config, tmp_path).reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)

    prompt_path = reviews_dir / "pr-100" / "review-prompt.md"
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text("packet", encoding="utf-8")
    old_mtime = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    os.utime(prompt_path, (old_mtime, old_mtime))

    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "issue_number": 10,
        "prompt_path": str(prompt_path),
    }
    save_state(paths.state_file, state)

    gh = FakeGitHub(
        prs=[_pr(100, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.pr_open])],
    )
    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "pr_status_normalized"
    ]
    assert len(drift) == 1
    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["100"]["status"] == PASSIVE_OPEN_STATUS
    save_state(paths.state_file, new_state)

    _detect_and_handle_stalled_reviews(
        reviews_dir,
        paths.state_file,
        config,
        tmp_path / "repo",
        write_gate=_wg(paths.state_file),
    )

    final_state = load_state(paths.state_file)
    assert final_state["prs"]["100"]["status"] == PASSIVE_OPEN_STATUS
    assert final_state["prs"]["100"].get("review_dispatch_status") is None
    assert not any(
        event.get("kind") == "review_dispatch_stalled" for event in final_state.get("events", [])
    )


def test_valid_status_and_healthy_labels_produce_no_normalization_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(70, "OPEN", head_ref="agent/issue-50-x")],
        issues=[_issue(50, [config.labels.pr_open, config.labels.reviewing])],
    )
    state = empty_state()
    state["issues"]["50"] = {"number": 50, "status": "reviewing"}
    state["prs"]["70"] = {"issue_number": 50, "status": "reviewing"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "issue_active_label_with_open_pr"] == []
    assert [item for item in drift if item.kind == "issue_status_normalized"] == []
    assert [item for item in drift if item.kind == "pr_status_normalized"] == []


def test_second_pass_after_orphan_repair_is_idempotent() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "ready"}

    first_drift = detect_drift(gh, state, config)
    matches = [item for item in first_drift if item.kind == "issue_active_label_with_open_pr"]
    assert len(matches) == 1

    new_state = apply_fixes(gh, state, matches, config)

    gh2 = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready, config.labels.pr_open])],
    )
    second_drift = detect_drift(gh2, new_state, config)

    assert [item for item in second_drift if item.issue_number == 40] == []


def test_escalated_status_zero_labels_converges_instead_of_self_heal() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    assert len(issue_40_items) == 1
    item = issue_40_items[0]
    assert item.kind == "escalated_labels_converged"
    assert item.add_labels == (config.labels.human_needed,)
    assert item.remove_labels == ()
    assert not any(
        i.kind == "issue_active_label_with_open_pr" for i in full_drift if i.issue_number == 40
    )

    new_state = apply_fixes(gh, state, issue_40_items, config)
    assert (40, config.labels.human_needed) in gh.labels_added
    assert new_state["issues"]["40"]["status"] == "escalated"


def test_mechanical_escalated_status_zero_labels_converges_to_operator_queue() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated", "reason_class": "mechanical"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    assert len(issue_40_items) == 1
    item = issue_40_items[0]
    assert item.kind == "escalated_labels_converged"
    assert item.add_labels == (config.labels.operator_queue,)
    assert item.remove_labels == ()

    new_state = apply_fixes(gh, state, issue_40_items, config)
    assert (40, config.labels.operator_queue) in gh.labels_added
    assert (40, config.labels.human_needed) not in gh.labels_added
    assert new_state["issues"]["40"]["status"] == "escalated"


def test_mechanical_escalated_status_with_correct_label_does_not_clobber() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready, config.labels.operator_queue])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated", "reason_class": "mechanical"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    convergence_items = [
        item for item in issue_40_items if item.kind == "escalated_labels_converged"
    ]
    assert convergence_items == []
    assert {item.kind for item in issue_40_items} == {"terminal_state_stale"}


def test_escalated_status_with_stale_active_label_strips_it() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[
            _issue(
                40,
                [config.labels.ready, config.labels.human_needed, config.labels.needs_rework],
            )
        ],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    convergence_items = [
        item for item in issue_40_items if item.kind == "escalated_labels_converged"
    ]
    assert len(convergence_items) == 1
    item = convergence_items[0]
    assert item.add_labels == ()
    assert item.remove_labels == (config.labels.needs_rework,)
    assert {item.kind for item in issue_40_items} == {
        "escalated_labels_converged",
        "terminal_state_stale",
    }


def test_escalated_status_with_correct_labels_is_no_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready, config.labels.human_needed])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated"}

    full_drift = detect_drift(gh, state, config)
    issue_40_kinds = {item.kind for item in full_drift if item.issue_number == 40}
    assert issue_40_kinds == {"terminal_state_stale"}


def test_no_open_pr_repair_skips_terminal_labeled_issue() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[
            _issue(
                41,
                [config.labels.ready, config.labels.human_needed, config.labels.in_progress],
            )
        ],
    )
    state = empty_state()

    full_drift = detect_drift(gh, state, config)
    kinds = {item.kind for item in full_drift if item.issue_number == 41}
    assert "issue_active_label_no_open_pr" not in kinds
    assert kinds == {"done_label_with_active_labels", "terminal_state_stale"}


def test_valid_issue_statuses_covers_every_assigned_status_literal() -> None:
    import re
    from pathlib import Path

    import charlie_work
    from charlie_work.state import VALID_ISSUE_STATUSES

    pattern = re.compile(
        r'["\']status["\']\s*(?::|\]\s*=)\s*["\']([a-z_]+)["\']'
        r"|\b(?:restored_)?status\s*=\s*[\"']([a-z_]+)[\"']"
    )
    found: set[str] = set()
    for py in Path(charlie_work.__file__).parent.rglob("*.py"):
        for match in pattern.finditer(py.read_text(encoding="utf-8")):
            found.add(match.group(1) or match.group(2))

    pr_or_event_only = {
        "merged",
        "janitor_blocked",
        "mergequeue",
        "pending",
        "unclaimed",
        "already",
        "conflict",
        "deferred",
        "error",
        "status",
        "queued",
        "open",
    }

    unclassified = found - VALID_ISSUE_STATUSES - pr_or_event_only
    assert unclassified == set(), (
        f"status literals {sorted(unclassified)} are assigned in src/charlie_work "
        "but are classified neither as issue statuses (state.VALID_ISSUE_STATUSES) "
        "nor as PR/event-only statuses (this test's allowlist); classify them or "
        "reconcile's normalization sweep will strip them from live records"
    )
    assert {"manifest_written", "dispatch_failed"} <= found


def test_closed_issue_with_dispatch_failed_status_is_finalized() -> None:
    config = OrchestratorConfig()
    for stuck_status in ("dispatch_failed", "manifest_written"):
        gh = FakeGitHub(prs=[], issues=[_issue(90, [], state="CLOSED")])
        state = empty_state()
        state["issues"]["90"] = {"number": 90, "status": stuck_status}

        drift = [
            item
            for item in detect_drift(gh, state, config)
            if item.kind == "state_active_status_issue_closed"
        ]
        assert len(drift) == 1, f"no finalization drift for status {stuck_status!r}"
        new_state = apply_fixes(gh, state, drift, config)
        assert new_state["issues"]["90"]["status"] == "closed"


def test_active_state_statuses_is_valid_minus_deliberate_exclusions() -> None:
    from charlie_work.reconcile import ACTIVE_STATE_STATUSES
    from charlie_work.state import VALID_ISSUE_STATUSES

    deliberate_exclusions = {"closed", "approved", "blocked"}
    assert ACTIVE_STATE_STATUSES == VALID_ISSUE_STATUSES - deliberate_exclusions


def test_detect_drift_finalizes_closed_escalated_issue_on_local_backend(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    issues_dir = tmp_path / "docs" / "issues"
    _write_local_issue(
        issues_dir,
        131,
        "closed-escalated",
        "closed escalated",
        "closed",
        f"[{config.labels.done}]",
        "merged already.",
    )
    gh = LocalFileGitHub(
        repo_root=tmp_path,
        issues_dir=issues_dir,
        state_dir=".var/charlie-work",
    )
    state = empty_state()
    state["issues"]["131"] = {"number": 131, "status": "escalated"}

    drift = detect_drift(gh, state, config)

    assert [item.kind for item in drift] == ["state_active_status_issue_closed"]
    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["131"]["status"] == "closed"


def test_open_escalated_issue_is_untouched_on_local_backend(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    issues_dir = tmp_path / "docs" / "issues"
    _write_local_issue(
        issues_dir,
        132,
        "open-escalated",
        "open escalated",
        "open",
        f"[{config.labels.human_needed}]",
        "waiting on human.",
    )
    gh = LocalFileGitHub(
        repo_root=tmp_path,
        issues_dir=issues_dir,
        state_dir=".var/charlie-work",
    )
    state = empty_state()
    state["issues"]["132"] = {
        "number": 132,
        "status": "escalated",
        "terminal_since": datetime.now(UTC).isoformat(),
    }

    assert detect_drift(gh, state, config) == []


def test_pr_surface_detectors_answer_empty_on_local_backend(tmp_path: Path) -> None:
    issues_dir = tmp_path / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    gh = LocalFileGitHub(
        repo_root=tmp_path,
        issues_dir=issues_dir,
        state_dir=".var/charlie-work",
    )
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(mergequeue_label="mergequeue"),
    )

    assert detect_aviator_stale_blocked(gh, config, repo_root=tmp_path) == []
    assert detect_mergequeue_not_approved(gh, config, repo_root=tmp_path) == []
    assert detect_mergequeue_wedged(gh, config, empty_state(), repo_root=tmp_path) == []
