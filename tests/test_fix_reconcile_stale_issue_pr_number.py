from __future__ import annotations

from datetime import UTC, datetime, timedelta

from charlie_work.config import OrchestratorConfig
from charlie_work.reconcile import apply_fixes, detect_drift
from charlie_work.state import empty_state

from _reconcile_fixtures import FakeGitHub, _issue, _pr


def test_stale_issue_pr_number_repoints_cache_to_open_linked_pr() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(1214, "CLOSED", head_ref="fix/dead-attempt", body="Closes #1068\n\nstale"),
            _pr(1405, "OPEN", head_ref="fix/janitor-gate", body="Closes #1068\n\nlive"),
        ],
        issues=[_issue(1068, [config.labels.ready, config.labels.pr_open])],
    )
    state = empty_state()
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "open_passive",
        "pr_number": 1214,
        "title": "cached title",
    }

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "stale_issue_pr_number"
    ]
    assert len(drift) == 1
    assert drift[0].issue_number == 1068
    assert drift[0].pr_number == 1405

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["1068"]["pr_number"] == 1405
    assert new_state["issues"]["1068"]["status"] == "open_passive"
    assert new_state["issues"]["1068"]["title"] == "cached title"

    second = [
        item
        for item in detect_drift(gh, new_state, config)
        if item.kind == "stale_issue_pr_number"
    ]
    assert second == []


def test_stale_issue_pr_number_picks_lowest_open_linked_pr() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(1501, "OPEN", head_ref="fix/b", body="Closes #1068"),
            _pr(1405, "OPEN", head_ref="fix/a", body="Closes #1068"),
        ],
        issues=[_issue(1068, [config.labels.ready, config.labels.pr_open])],
    )
    state = empty_state()
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "open_passive",
        "pr_number": 1501,
    }

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "stale_issue_pr_number"
    ]
    assert len(drift) == 1
    assert drift[0].pr_number == 1405

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["1068"]["pr_number"] == 1405


def test_stale_issue_pr_number_populates_missing_key() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1405, "OPEN", head_ref="fix/janitor-gate", body="Closes #1068")],
        issues=[_issue(1068, [config.labels.ready, config.labels.pr_open])],
    )
    state = empty_state()
    state["issues"]["1068"] = {"number": 1068, "status": "open_passive"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "stale_issue_pr_number"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["1068"]["pr_number"] == 1405


def test_stale_issue_pr_number_does_not_fire_when_cache_matches_open_pr() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1405, "OPEN", head_ref="fix/janitor-gate", body="Closes #1068")],
        issues=[_issue(1068, [config.labels.ready, config.labels.pr_open])],
    )
    state = empty_state()
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "open_passive",
        "pr_number": 1405,
    }

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "stale_issue_pr_number"
    ]
    assert drift == []


def test_stale_issue_pr_number_does_not_fire_without_open_linked_pr() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    gh = FakeGitHub(
        prs=[
            _pr(
                1214,
                "CLOSED",
                head_ref="fix/dead-attempt",
                body="Closes #1068",
                closed_at=closed_at,
            )
        ],
        issues=[_issue(1068, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["1068"] = {"number": 1068, "pr_number": 1214}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "stale_issue_pr_number"
    ]
    assert drift == []


def test_stale_issue_pr_number_does_not_fire_for_closed_issue() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(1405, "OPEN", head_ref="fix/janitor-gate", body="Closes #1068")],
        issues=[_issue(1068, [config.labels.done], state="CLOSED")],
    )
    state = empty_state()
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "closed",
        "pr_number": 1214,
    }

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "stale_issue_pr_number"
    ]
    assert drift == []


def test_stale_issue_pr_number_self_heal_stops_pr_open_label_flap() -> None:
    config = OrchestratorConfig()
    now = datetime.now(UTC)
    closed_at = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    issue = _issue(1068, [config.labels.ready, config.labels.pr_open])
    gh = FakeGitHub(
        prs=[
            _pr(
                1214,
                "CLOSED",
                head_ref="fix/dead-attempt",
                body="Closes #1068\n\nsuperseded attempt",
                closed_at=closed_at,
            ),
            _pr(
                1405,
                "OPEN",
                head_ref="fix/janitor-cross-pr-revert",
                body="Closes #1068\n\nfix(janitor): detect_cross_pr_revert fails closed",
            ),
        ],
        issues=[issue],
    )
    state = empty_state()
    state["issues"]["1068"] = {
        "number": 1068,
        "status": "open_passive",
        "pr_number": 1214,
        "dispatch_pending_at": (now - timedelta(days=6)).isoformat().replace("+00:00", "Z"),
        "terminal_since": (now - timedelta(days=6)).isoformat().replace("+00:00", "Z"),
    }

    flap_kinds = {
        "closed_unmerged_pr_active_labels",
        "closed_unmerged_pr_issue_state_converged",
        "issue_active_label_with_open_pr",
        "stale_issue_pr_number",
    }
    label_history: list[frozenset[str]] = []
    kinds_by_pass: list[set[str]] = []
    for _ in range(4):
        drift = detect_drift(gh, state, config)
        state = apply_fixes(gh, state, drift, config)
        names = {entry["name"] for entry in issue["labels"]}
        names.difference_update(label for n, label in gh.labels_removed if n == 1068)
        names.update(label for n, label in gh.labels_added if n == 1068)
        issue["labels"] = [{"name": name} for name in sorted(names)]
        gh.labels_added.clear()
        gh.labels_removed.clear()
        label_history.append(frozenset(names))
        kinds_by_pass.append({item.kind for item in drift if item.issue_number == 1068})

    assert state["issues"]["1068"]["pr_number"] == 1405
    assert "stale_issue_pr_number" in kinds_by_pass[0]
    assert all("stale_issue_pr_number" not in kinds for kinds in kinds_by_pass[1:])

    assert (
        label_history[-1]
        == label_history[-2]
        == frozenset({config.labels.ready, config.labels.pr_open})
    )

    assert kinds_by_pass[-1] & flap_kinds == set()
