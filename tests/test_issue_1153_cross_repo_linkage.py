from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.reconcile import apply_fixes, detect_drift
from charlie_work.state import load_state, save_state
from charlie_work.write_gate import WriteGate

from _reconcile_fixtures import FakeGitHub, _issue, _pr
from _host_fixtures import host_probe


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def test_open_pr_with_cross_repo_closing_ref_emits_linkage_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(
                1147,
                "OPEN",
                head_ref="agent/issue-1497-fix-review-pipeline",
                body="Closes #1497\n\nFixes the review pipeline's blindness.",
            )
        ],
        issues=[_issue(123, [config.labels.ready])],
    )
    state = {"issues": {}, "prs": {}, "events": []}

    drift = detect_drift(gh, state, config)

    linkage_items = [d for d in drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(linkage_items) == 1
    item = linkage_items[0]
    assert item.pr_number == 1147
    assert item.issue_number == 1497
    assert "1497" in item.detail
    assert "no such issue exists in this repo" in item.detail


def test_open_pr_with_resolvable_closing_ref_does_not_emit_linkage_drift() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(
                456,
                "OPEN",
                head_ref="agent/issue-123-fix-search",
                body="Closes #123\n\nTests: regression coverage added.",
            )
        ],
        issues=[_issue(123, [config.labels.ready])],
    )
    state = {"issues": {}, "prs": {}, "events": []}

    drift = detect_drift(gh, state, config)

    linkage_items = [d for d in drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(linkage_items) == 0


def test_linkage_drift_apply_fixes_tracks_pr_and_emits_event(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[
            _pr(
                1147,
                "OPEN",
                head_ref="agent/issue-1497-fix-review-pipeline",
                body="Closes #1497\n\nFixes the review pipeline.",
            )
        ],
        issues=[_issue(123, [config.labels.ready])],
    )
    state = {"issues": {}, "prs": {}, "events": []}
    save_state(paths.state_file, state)

    drift = detect_drift(gh, state, config)
    linkage_items = [d for d in drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(linkage_items) == 1

    new_state = apply_fixes(
        gh,
        state,
        linkage_items,
        config,
        state_path=paths.state_file,
    )

    pr_entry = new_state["prs"].get("1147")
    assert pr_entry is not None
    assert pr_entry["number"] == 1147
    assert pr_entry["issue_number"] == 1497
    assert pr_entry.get("status") != "escalated"
    assert "escalation_reason" not in pr_entry

    reconcile_events = [e for e in new_state["events"] if e["kind"] == "reconcile"]
    assert len(reconcile_events) == 1
    assert reconcile_events[0]["payload"]["kind"] == "pr_linked_issue_not_in_repo"
    assert reconcile_events[0]["payload"]["pr_number"] == 1147
    assert reconcile_events[0]["payload"]["issue_number"] == 1497


def test_linkage_drift_does_not_overwrite_existing_active_status() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(
                1147,
                "OPEN",
                head_ref="agent/issue-1497-fix-review-pipeline",
                body="Closes #1497",
            )
        ],
        issues=[_issue(123, [config.labels.ready])],
    )
    state = {
        "issues": {},
        "prs": {"1147": {"number": 1147, "status": "reviewing"}},
        "events": [],
    }

    drift = detect_drift(gh, state, config)
    linkage_items = [d for d in drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(linkage_items) == 1

    new_state = apply_fixes(gh, state, linkage_items, config)

    pr_entry = new_state["prs"]["1147"]
    assert pr_entry["status"] == "reviewing"
    assert pr_entry["issue_number"] == 1497


def test_linkage_drift_self_heals_after_apply_fixes(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(
        prs=[
            _pr(
                1147,
                "OPEN",
                head_ref="agent/issue-1497-fix-review-pipeline",
                body="Closes #1497\n\nFixes the review pipeline.",
            )
        ],
        issues=[_issue(123, [config.labels.ready])],
    )
    state = {"issues": {}, "prs": {}, "events": []}
    save_state(paths.state_file, state)

    drift = detect_drift(gh, state, config)
    linkage_items = [d for d in drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(linkage_items) == 1

    new_state = apply_fixes(
        gh,
        state,
        linkage_items,
        config,
        state_path=paths.state_file,
    )

    second_drift = detect_drift(gh, new_state, config)
    second_linkage = [d for d in second_drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(second_linkage) == 0


def test_linkage_drift_self_heals_with_existing_active_status() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[
            _pr(
                1147,
                "OPEN",
                head_ref="agent/issue-1497-fix-review-pipeline",
                body="Closes #1497",
            )
        ],
        issues=[_issue(123, [config.labels.ready])],
    )
    state = {
        "issues": {},
        "prs": {"1147": {"number": 1147, "status": "reviewing"}},
        "events": [],
    }

    drift = detect_drift(gh, state, config)
    linkage_items = [d for d in drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(linkage_items) == 1

    new_state = apply_fixes(gh, state, linkage_items, config)
    assert new_state["prs"]["1147"]["status"] == "reviewing"
    assert new_state["prs"]["1147"]["issue_number"] == 1497

    second_drift = detect_drift(gh, new_state, config)
    second_linkage = [d for d in second_drift if d.kind == "pr_linked_issue_not_in_repo"]
    assert len(second_linkage) == 0


def _write_post_mortem_sidecar(
    sessions_dir: Path,
    issue_number: int,
    attempts: list[dict[str, Any]],
) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"issue-{issue_number}.post-mortem.json"
    payload = {
        "issue_number": issue_number,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "db_path": "",
        "matched": False,
        "attempts": attempts,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def test_is_zero_artifact_dispatch_loop_true_when_all_attempts_zero() -> None:
    from charlie_work.workflow import _is_zero_artifact_dispatch_loop

    with tempfile.TemporaryDirectory() as tmpdir:
        sessions_dir = Path(tmpdir) / "sessions"
        _write_post_mortem_sidecar(
            sessions_dir,
            1497,
            [
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-1",
                    "ahead_of_main": 0,
                    "recorded_at": "2026-08-12T13:11:00Z",
                },
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-2",
                    "ahead_of_main": 0,
                    "recorded_at": "2026-08-12T14:00:00Z",
                },
            ],
        )
        assert _is_zero_artifact_dispatch_loop(sessions_dir, 1497) is True


def test_is_zero_artifact_dispatch_loop_false_when_one_attempt() -> None:
    from charlie_work.workflow import _is_zero_artifact_dispatch_loop

    with tempfile.TemporaryDirectory() as tmpdir:
        sessions_dir = Path(tmpdir) / "sessions"
        _write_post_mortem_sidecar(
            sessions_dir,
            1497,
            [
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-1",
                    "ahead_of_main": 0,
                    "recorded_at": "2026-08-12T13:11:00Z",
                },
            ],
        )
        assert _is_zero_artifact_dispatch_loop(sessions_dir, 1497) is False


def test_is_zero_artifact_dispatch_loop_false_when_any_attempt_nonzero() -> None:
    from charlie_work.workflow import _is_zero_artifact_dispatch_loop

    with tempfile.TemporaryDirectory() as tmpdir:
        sessions_dir = Path(tmpdir) / "sessions"
        _write_post_mortem_sidecar(
            sessions_dir,
            1497,
            [
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-1",
                    "ahead_of_main": 0,
                    "recorded_at": "2026-08-12T13:11:00Z",
                },
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-2",
                    "ahead_of_main": 3,
                    "recorded_at": "2026-08-12T14:00:00Z",
                },
            ],
        )
        assert _is_zero_artifact_dispatch_loop(sessions_dir, 1497) is False


def test_is_zero_artifact_dispatch_loop_false_when_no_sidecar() -> None:
    from charlie_work.workflow import _is_zero_artifact_dispatch_loop

    with tempfile.TemporaryDirectory() as tmpdir:
        sessions_dir = Path(tmpdir) / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        assert _is_zero_artifact_dispatch_loop(sessions_dir, 1497) is False


def test_is_zero_artifact_dispatch_loop_false_when_ahead_of_main_none() -> None:
    from charlie_work.workflow import _is_zero_artifact_dispatch_loop

    with tempfile.TemporaryDirectory() as tmpdir:
        sessions_dir = Path(tmpdir) / "sessions"
        _write_post_mortem_sidecar(
            sessions_dir,
            1497,
            [
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-1",
                    "ahead_of_main": None,
                    "recorded_at": "2026-08-12T13:11:00Z",
                },
                {
                    "ref": "refs/charlie/attempts/issue-1497/attempt-2",
                    "ahead_of_main": 0,
                    "recorded_at": "2026-08-12T14:00:00Z",
                },
            ],
        )
        assert _is_zero_artifact_dispatch_loop(sessions_dir, 1497) is False


def test_orphan_sweep_escalates_zero_artifact_loop(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers
    from _fakes_github import FakeGitHub as CWFakeGitHub

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["1497"] = {
        "status": "dispatched",
        "dispatched_at": "2026-08-12T13:11:00Z",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    _write_post_mortem_sidecar(
        sessions_dir,
        1497,
        [
            {
                "ref": "refs/charlie/attempts/issue-1497/attempt-1",
                "ahead_of_main": 0,
                "recorded_at": "2026-08-12T13:11:00Z",
            },
            {
                "ref": "refs/charlie/attempts/issue-1497/attempt-2",
                "ahead_of_main": 0,
                "recorded_at": "2026-08-12T14:00:00Z",
            },
        ],
    )

    fake_gh = CWFakeGitHub()
    fake_gh.issues = [
        {
            "number": 1497,
            "title": "review pipeline blind to merge-conflicting PRs",
            "url": "https://example.test/issues/1497",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["1497"]

    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "zero_artifact_dispatch_loop"

    assert (1497, config.labels.ready) not in fake_gh.labels_added

    assert (1497, config.labels.human_needed) in fake_gh.labels_added

    events = [e for e in state["events"] if e["kind"] == "session_failed_escalated"]
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == "zero_artifact_dispatch_loop"


def test_orphan_sweep_relabels_when_not_zero_artifact_loop(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.workflow import _detect_and_handle_orphaned_workers
    from _fakes_github import FakeGitHub as CWFakeGitHub

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        "status": "dispatched",
        "dispatched_at": "2026-08-12T13:11:00Z",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
    }
    save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    _write_post_mortem_sidecar(
        sessions_dir,
        207,
        [
            {
                "ref": "refs/charlie/attempts/issue-207/attempt-1",
                "ahead_of_main": 0,
                "recorded_at": "2026-08-12T13:11:00Z",
            },
        ],
    )

    fake_gh = CWFakeGitHub()
    fake_gh.issues = [
        {
            "number": 207,
            "title": "some issue",
            "url": "https://example.test/issues/207",
            "body": "",
            "labels": [{"name": config.labels.in_progress}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = []

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir, paths.state_file, config, fake_gh, write_gate=_wg(paths.state_file)
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]

    assert entry["status"] != "escalated"
    assert (207, config.labels.ready) in fake_gh.labels_added
    assert (207, config.labels.human_needed) not in fake_gh.labels_added
