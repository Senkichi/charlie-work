from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.merge_finalize import _merged_issue_fields
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import DriftItem, apply_fixes
from charlie_work.state import empty_state, load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub
from _review_fixtures import _required_checks_config


def _write_approved_decision(tmp_path: Path, pr_number: int) -> None:
    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )


def _seed_issue(app: OrchestratorApp, issue_number: int, **fields: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"number": issue_number, **fields}
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"][str(issue_number)] = entry
        save_state(app.paths.state_file, state)
    return entry


def _merge_app(tmp_path: Path):
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    return OrchestratorApp(tmp_path, paths, config, fake_gh), fake_gh, config


def test_internal_merge_finalizes_issue_state(tmp_path: Path) -> None:
    app, fake_gh, config = _merge_app(tmp_path)
    _write_approved_decision(tmp_path, 456)
    _seed_issue(
        app,
        123,
        status="approved",
        branch="agent/issue-123-fix-search",
        labels=["automated-ready", "bug"],
    )

    result = app.merge_ready(456, merge=True)
    assert result.ok is True

    state = load_state(app.paths.state_file)
    pr_entry = state["prs"]["456"]
    assert pr_entry["status"] == "merged"
    assert pr_entry["merged"] is True
    assert "merged_at" in pr_entry

    issue_entry = state["issues"]["123"]
    assert issue_entry["status"] == "closed"
    assert issue_entry["merge_alert"] == "OK"
    assert "labels" not in issue_entry

    assert (123, config.labels.done) in fake_gh.labels_added
    removed_labels = {label for _n, label in fake_gh.labels_removed if _n == 123}
    assert config.labels.ready in removed_labels
    assert 123 in fake_gh.closed_issues


def test_internal_merge_failure_leaves_issue_untouched(tmp_path: Path) -> None:
    app, _fake_gh, _config = _merge_app(tmp_path)
    _write_approved_decision(tmp_path, 456)
    _seed_issue(app, 123, status="approved", labels=["automated-ready"])

    result = app.merge_ready(456, merge=False)
    assert result.ok is True

    state = load_state(app.paths.state_file)
    issue_entry = state["issues"]["123"]
    assert issue_entry["status"] == "approved"
    assert issue_entry["labels"] == ["automated-ready"]
    assert state["prs"]["456"].get("status") != "merged"


def test_merge_ready_reentry_converges_half_finalized_issue(tmp_path: Path) -> None:
    app, _fake_gh, _config = _merge_app(tmp_path)
    _seed_issue(
        app,
        123,
        status="approved",
        merge_alert="merge_failed",
        labels=["agent:pr-open"],
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "merged",
            "merged": True,
        }
        save_state(app.paths.state_file, state)

    result = app.merge_ready(456, merge=True)
    assert result.ok is True

    issue_entry = load_state(app.paths.state_file)["issues"]["123"]
    assert issue_entry["status"] == "closed"
    assert issue_entry["merge_alert"] == "OK"
    assert "labels" not in issue_entry


class _FakeGitHubOutsideMergedWindow(FakeGitHub):
    def merged_pr_list(self):
        return []


def test_external_and_internal_doors_share_one_field_set(tmp_path: Path) -> None:
    from charlie_work.orchestration.state_merge_train import (
        _finalize_externally_merged_issues,
    )

    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _FakeGitHubOutsideMergedWindow()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    seeded = _seed_issue(
        app,
        123,
        status="approved",
        merge_alert="merge_failed",
        labels=["agent:reviewing", "automated-ready"],
    )
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.issues[0]["state"] = "CLOSED"
    fake_gh.issues[0]["labels"] = [{"name": config.labels.ready}]

    _finalize_externally_merged_issues(app)

    expected = _merged_issue_fields(seeded, 123)
    actual = load_state(app.paths.state_file)["issues"]["123"]
    assert actual == expected
    assert actual["status"] == "closed"
    assert "labels" not in actual


def test_dispatch_merged_pr_references_door_shares_field_set(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    seeded = _seed_issue(
        app,
        123,
        status="reviewing",
        merge_alert="merge_failed",
        labels=["agent:pr-open", "automated-ready"],
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {"status": "mergequeue", "issue_number": 123}
        save_state(app.paths.state_file, state)
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["labels"] = [{"name": "mergequeue"}]
    fake_gh.issues[0]["state"] = "CLOSED"
    fake_gh.issues[0]["labels"] = [
        {"name": config.labels.ready},
        {"name": config.labels.pr_open},
    ]

    result = app.dispatch(limit=1)
    assert result.ok is True
    assert result.data["merged_pr_closed_issue_numbers"] == [123]

    expected = _merged_issue_fields(seeded, 123)
    actual = load_state(app.paths.state_file)["issues"]["123"]
    assert actual == expected
    assert actual["status"] == "closed"
    assert "labels" not in actual


def test_reconcile_merged_outside_orchestrator_door_shares_field_set() -> None:
    config = _required_checks_config()
    gh = FakeGitHub()
    state = empty_state()
    seeded = {
        "number": 123,
        "status": "approved",
        "merge_alert": "merge_failed",
        "labels": ["agent:pr-open", "automated-ready"],
    }
    state["issues"]["123"] = dict(seeded)
    state["prs"]["456"] = {
        "number": 456,
        "issue_number": 123,
        "status": "reviewing",
    }
    drift = [
        DriftItem(
            kind="merged_outside_orchestrator",
            issue_number=123,
            pr_number=456,
            detail="PR #456 is MERGED on GitHub but state status is 'reviewing'",
            fix_actions=(
                "mark state prs[456].status = 'merged'",
                "finalize state issues[123] via merged-issue field set",
            ),
        )
    ]

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["prs"]["456"]["status"] == "merged"
    expected = _merged_issue_fields(seeded, 123)
    actual = new_state["issues"]["123"]
    assert actual == expected
    assert actual["status"] == "closed"
    assert actual["merge_alert"] == "OK"
    assert "labels" not in actual
    assert state["issues"]["123"]["status"] == "approved"
    assert (123, config.labels.done) in gh.labels_added
    assert 123 in gh.closed_issues


def test_merged_issue_fields_preserves_unrelated_fields() -> None:
    entry = {
        "number": 123,
        "status": "approved",
        "branch": "agent/issue-123-fix-search",
        "worker_pid": 4242,
        "labels": ["stale"],
    }
    merged = _merged_issue_fields(entry, 123)
    assert merged["status"] == "closed"
    assert merged["merge_alert"] == "OK"
    assert merged["branch"] == "agent/issue-123-fix-search"
    assert merged["worker_pid"] == 4242
    assert "labels" not in merged
    assert entry["status"] == "approved"
    assert entry["labels"] == ["stale"]
