from __future__ import annotations

import sys
from pathlib import Path

from _fakes_github import FakeGitHub
from _host_fixtures import host_probe
from charlie_work.config import AutoMergeConfig, OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _stale_branch_pr() -> list[dict]:
    return [
        {
            "number": 1660,
            "title": "docs: update orchestrator docs",
            "url": "https://example.test/pull/1660",
            "headRefName": "agent/issue-709-job-cannon-docs-devin-orchestration",
            "baseRefName": "main",
            "headRefOid": "sha-stale-branch",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "body": "Docs maintenance. No issue — issue-less orchestrator rework.",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]


def test_merge_ready_stale_branch_name_does_not_key_rework_under_wrong_issue(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = _stale_branch_pr()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(1660, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    result = app.merge_ready(1660, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data["merge_attempt_alarm"] is True
    warning = result.data["merge_attempt_warning"]
    assert warning is not None
    assert "no linked issue, cannot route to rework" in warning
    assert result.data["issue"] is None

    state = load_state(paths.state_file)
    assert "709" not in state.get("issues", {})
    assert not any(e["kind"] == "merge_conflict_rework_requested" for e in state.get("events", []))
    assert not (paths.prs / "pr-1660" / "rework-prompt.md").exists()


def test_make_branch_issue_validator_rejects_closed_or_nonexistent_issue(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    validator = app._make_branch_issue_validator()
    assert validator is not None
    assert validator(123) is True
    assert validator(709) is False
    assert validator(999) is False


def test_make_branch_issue_validator_returns_none_on_api_failure(
    tmp_path: Path,
) -> None:
    from charlie_work.github import GitHubError

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class BrokenGitHub(FakeGitHub):
        def issue_list(self, labels=None, state=None):
            raise GitHubError("simulated API outage")

    app = OrchestratorApp(tmp_path, paths, config, BrokenGitHub())
    assert app._make_branch_issue_validator() is None


def _fake_with_closed_709() -> FakeGitHub:
    fake = FakeGitHub()
    fake.issues.append(
        {
            "number": 709,
            "title": "Old work merged long ago",
            "url": "https://example.test/issues/709",
            "body": "shipped",
            "labels": [],
            "state": "CLOSED",
        }
    )
    return fake


def test_make_branch_issue_validator_rejects_closed_issue_present_in_list(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _fake_with_closed_709()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    validator = app._make_branch_issue_validator()
    assert validator is not None
    assert validator(123) is True
    assert validator(709) is False
    assert validator(999) is False


def test_merge_ready_stale_branch_name_closed_issue_does_not_key_rework(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
            failed_attempt_alarm=1,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _fake_with_closed_709()
    fake_gh.prs = _stale_branch_pr()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(1660, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    result = app.merge_ready(1660, merge=False)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert result.data["merge_attempt_alarm"] is True
    warning = result.data["merge_attempt_warning"]
    assert warning is not None
    assert "no linked issue, cannot route to rework" in warning
    assert result.data["issue"] is None

    state = load_state(paths.state_file)
    assert "709" not in state.get("issues", {})
    assert not any(e["kind"] == "merge_conflict_rework_requested" for e in state.get("events", []))
    assert not (paths.prs / "pr-1660" / "rework-prompt.md").exists()


def _stale_branch_open_pr() -> dict:
    return {
        "number": 1660,
        "title": "docs: update orchestrator docs",
        "url": "https://example.test/pull/1660",
        "headRefName": "agent/issue-709-job-cannon-docs-devin-orchestration",
        "baseRefName": "main",
        "headRefOid": "sha-stale-branch",
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [{"name": "Tests passed", "status": "COMPLETED"}],
        "body": "Docs maintenance. No issue — issue-less orchestrator rework.",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }


def test_classify_dead_session_stale_branch_does_not_mask_escalation(
    tmp_path: Path,
) -> None:
    import json
    from datetime import UTC, datetime

    from charlie_work.config import DevinConfig, WorkerRoleConfig
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(sys.executable, "-c", "import sys; print('ok')"),
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = _fake_with_closed_709()
    fake_gh.prs = [_stale_branch_open_pr()]

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["709"] = {
            "number": 709,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "branch_name": "agent/issue-709-job-cannon-docs-devin-orchestration",
            "redispatch_at": [],
        }
        save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = sessions_dir / "issue-709.log"
    log_path.write_text("worktree contains local work, cannot reset\n", encoding="utf-8")

    sidecar_path = sessions_dir / "issue-709.json"
    record = SessionRecord(
        issue_number=709,
        branch="agent/issue-709-job-cannon-docs-devin-orchestration",
        worktree_path=str(tmp_path / "worktrees" / "agent-709"),
        prompt_path=str(paths.prs / "pr-1660" / "rework-prompt.md"),
        command=("devin", "--prompt-file", "rework-prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error="worktree creation failed: worktree contains local work",
        failure_kind="worktree_unsafe_shim_dirt",
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, paths.state_file, fake_gh, config, write_gate=_wg(paths.state_file)
    )

    state = load_state(paths.state_file)
    entry = state["issues"]["709"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worktree_unsafe_shim_dirt"
    assert (709, config.labels.operator_queue) in fake_gh.labels_added
    event_kinds = [e["kind"] for e in state["events"] if e["payload"].get("issue_number") == 709]
    assert "session_failed_escalated" in event_kinds


def test_orphaned_worker_stale_branch_does_not_bind_unrelated_pr(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.config import WatchdogConfig
    from charlie_work.state import load_state, save_state, state_lock
    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    config = OrchestratorConfig(
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = _fake_with_closed_709()
    fake_gh.prs = [_stale_branch_open_pr()]

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["709"] = {
            "number": 709,
            "status": "dispatched",
            "worker_pid": 99999,
            "worker_process_start_time": 1234567890.0,
            "dispatched_at": "2024-01-01T00:00:00Z",
        }
        save_state(paths.state_file, state)

    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
        )

    state = load_state(paths.state_file)
    wrong_subject_events = [
        e
        for e in state.get("events", [])
        if e["payload"].get("issue_number") == 709 and e["payload"].get("pr_number") == 1660
    ]
    assert wrong_subject_events == [], (
        f"stale branch name bound unrelated PR #1660 to closed issue #709: "
        f"{[e['kind'] for e in wrong_subject_events]}"
    )


def test_dispatch_claim_stale_branch_does_not_bind_unrelated_pr_to_closed_issue(
    tmp_path: Path,
) -> None:
    from unittest.mock import patch

    import charlie_work.workflow as workflow_mod
    from charlie_work.issue_linking import linked_issue_number as _real_linked

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)

    fake_gh = _fake_with_closed_709()
    for issue in fake_gh.issues:
        if issue["number"] == 709:
            issue["labels"] = [{"name": config.labels.ready}]
    fake_gh.prs = [_stale_branch_open_pr()]

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    calls: list[dict] = []

    def spy(pr, *, is_cross_repository, branch_prefix, branch_issue_validator=None):
        result = _real_linked(
            pr,
            is_cross_repository=is_cross_repository,
            branch_prefix=branch_prefix,
            branch_issue_validator=branch_issue_validator,
        )
        calls.append(
            {
                "pr_number": pr.get("number"),
                "branch_issue_validator": branch_issue_validator,
                "result": result,
            }
        )
        return result

    with patch.object(workflow_mod, "linked_issue_number", spy):
        result = app.dispatch()

    assert result.ok is True
    assert result.data["selected_count"] == 1, (
        f"expected exactly the real open issue #123 selected for dispatch, "
        f"got selected_count={result.data['selected_count']}"
    )
    session_issues = [s["issue_number"] for s in result.data["sessions"]]
    assert 123 in session_issues, (
        f"real open issue #123 was not claimed for dispatch: sessions={session_issues}"
    )
    assert 709 not in session_issues, (
        f"closed issue #709 was wrongly dispatched: sessions={session_issues}"
    )
    assert (123, config.labels.queued) in fake_gh.labels_added, (
        "agent:queued label was not added for #123 -- the real (non-dry-run) "
        "dispatch-claim branch did not run"
    )
    state = load_state(paths.state_file)
    entry_123 = state.get("issues", {}).get("123")
    assert entry_123 is not None, (
        "state.json has no issues['123'] entry -- the real claim phase "
        "(which stamps dispatch_pending) did not run"
    )
    assert entry_123.get("status") in ("dispatch_pending", "manifest_written", "dispatched"), (
        f"issues['123'] status is {entry_123.get('status')!r}, not a dispatch "
        "claim/launch status -- the real dispatch-claim branch did not run"
    )

    stale_calls = [c for c in calls if c["pr_number"] == 1660]
    assert stale_calls, (
        "dispatch path did not call linked_issue_number for the stale-branch PR #1660"
    )
    stale = stale_calls[0]
    assert stale["branch_issue_validator"] is not None, (
        "dispatch-claim pr_by_issue did not thread branch_issue_validator "
        "(stale branch-name binding not validated against the open-issue set)"
    )
    assert stale["result"] is None, (
        f"stale branch name bound unrelated PR #1660 to closed issue #709: "
        f"linked_issue_number returned {stale['result']}"
    )
    assert (709, config.labels.queued) not in fake_gh.labels_added, (
        "closed issue #709 received the agent:queued label -- the stale "
        "branch-name binding leaked into a real dispatch"
    )


def test_review_queue_stale_branch_does_not_bind_unrelated_pr_to_closed_issue(
    tmp_path: Path,
) -> None:
    import json
    from unittest.mock import patch

    import charlie_work.workflow as workflow_mod
    from charlie_work.issue_linking import linked_issue_number as _real_linked

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )

    fake_gh = _fake_with_closed_709()
    fake_gh.prs = [_stale_branch_open_pr()]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    calls: list[dict] = []

    def spy(pr, *, is_cross_repository, branch_prefix, branch_issue_validator=None):
        result = _real_linked(
            pr,
            is_cross_repository=is_cross_repository,
            branch_prefix=branch_prefix,
            branch_issue_validator=branch_issue_validator,
        )
        calls.append(
            {
                "pr_number": pr.get("number"),
                "branch_issue_validator": branch_issue_validator,
                "result": result,
            }
        )
        return result

    with patch.object(workflow_mod, "linked_issue_number", spy):
        result = app.review_queue()

    assert result.ok is True
    stale_calls = [c for c in calls if c["pr_number"] == 1660]
    assert stale_calls, (
        "review_queue did not call linked_issue_number for the stale-branch PR #1660"
    )
    stale = stale_calls[0]
    assert stale["branch_issue_validator"] is not None, (
        "review_queue did not thread branch_issue_validator through "
        "linked_issue_number (stale branch-name binding not validated "
        "against the open-issue set)"
    )
    assert stale["result"] is None, (
        f"stale branch name bound unrelated PR #1660 to closed issue #709 in "
        f"review_queue: linked_issue_number returned {stale['result']}"
    )
    queued_prs = [entry["pr"] for entry in result.data["queue"]]
    assert 1660 not in queued_prs, (
        f"stale-branch PR #1660 entered the review queue despite the rejected "
        f"binding: queue={queued_prs}"
    )


def test_detect_drift_launch_stalled_stale_branch_does_not_mask_relabel(
    tmp_path: Path,
) -> None:
    import json
    import os
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    from _reconcile_fixtures import FakeGitHub as ReconcileFakeGitHub
    from _reconcile_fixtures import _issue, _pr
    from _sessions_db_fixtures import make_sessions_db
    from charlie_work.config import PostMortemConfig
    from charlie_work.devin_shell import SessionRecord
    from charlie_work.paths import resolved_layout
    from charlie_work.reconcile import detect_drift
    from charlie_work.state import empty_state

    config = OrchestratorConfig(
        post_mortem=PostMortemConfig(db_path=str(tmp_path / "sessions.db"))
    )
    gh = ReconcileFakeGitHub(
        prs=[
            _pr(
                1660,
                state="OPEN",
                head_ref="agent/issue-999-stale-branch-from-merged-pr",
                body="Docs maintenance. No issue — issue-less orchestrator rework.",
            )
        ],
        issues=[_issue(709, [config.labels.in_progress])],
    )
    state = empty_state()

    worktree_path = "/tmp/worktree-709"
    now = datetime.now(UTC)

    db_path = tmp_path / "sessions.db"
    make_sessions_db(
        db_path,
        session_id="sess-709",
        working_directory=worktree_path,
        created_at=now.isoformat(),
        rows=[
            {
                "role": "assistant",
                "content": "still working",
                "created_at": (now - timedelta(minutes=20)).isoformat(),
            }
        ],
    )

    sessions_dir = resolved_layout(config, tmp_path).sessions_dir
    sessions_dir.mkdir(parents=True, exist_ok=True)

    log_path = sessions_dir / "issue-709.log"
    log_path.write_text("[shim] .devin infra materialized\n", encoding="utf-8")
    old_time = now - timedelta(minutes=20)
    os.utime(log_path, (old_time.timestamp(), old_time.timestamp()))

    fake_pid = 99999
    fake_start_time = 1700000000.0

    from charlie_work.devin_shell import _sidecar_path as devin_sidecar_path

    sidecar_path = devin_sidecar_path(sessions_dir, 709)
    record = SessionRecord(
        issue_number=709,
        branch="agent/issue-709-real-work",
        worktree_path=worktree_path,
        prompt_path="/tmp/prompt-709.md",
        command=("devin", "prompt.md"),
        pid=fake_pid,
        started_at=now.isoformat().replace("+00:00", "Z"),
        log_path=str(log_path),
        error=None,
        process_start_time=fake_start_time,
    )
    sidecar_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    (sessions_dir / "issue-709.claude.json").unlink(missing_ok=True)

    kill_calls: list[tuple[int, float | None]] = []

    def fake_kill(pid: int, expected_start_time: float | None = None) -> list[int]:
        kill_calls.append((pid, expected_start_time))
        return [pid]

    with (
        patch("charlie_work.worker_fate.is_alive", return_value=True),
        patch("charlie_work.reconcile_worker_sweep.kill_process_tree", fake_kill),
    ):
        drift = detect_drift(gh, state, config, repo_root=tmp_path)

    assert len(kill_calls) == 1, (
        f"Expected kill_process_tree to be called exactly once, got {kill_calls}"
    )

    not_in_repo = [
        d for d in drift if d.kind == "pr_linked_issue_not_in_repo" and d.pr_number == 1660
    ]
    assert not not_in_repo, (
        f"stale-branch PR #1660 bound to nonexistent issue #999 in detect_drift: "
        f"{[d.detail for d in not_in_repo]}"
    )

    relabeled = [
        d
        for d in drift
        if d.kind == "session_failed_relabeled"
        and d.issue_number == 709
        and d.reason == "launch_stalled_no_open_pr"
    ]
    assert relabeled, (
        f"expected session_failed_relabeled drift for issue #709 with "
        f"reason=launch_stalled_no_open_pr; drift kinds were: "
        f"{[(d.kind, d.issue_number, getattr(d, 'reason', None)) for d in drift]}"
    )
    assert relabeled[0].pr_number is None, (
        f"session_failed_relabeled for #709 should have pr_number=None "
        f"(no open PR for #709), got {relabeled[0].pr_number}"
    )


def test_detect_mergequeue_wedged_stale_branch_does_not_escalate_wrong_issue(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from _reconcile_fixtures import FakeGitHub as ReconcileFakeGitHub
    from _reconcile_fixtures import _issue, _pr
    from charlie_work.reconcile import (
        AVIATOR_CHECK_NAME,
        apply_fixes,
        detect_mergequeue_wedged,
    )
    from charlie_work.state import empty_state

    class _ReconcileFakeGitHubWithIssueList(ReconcileFakeGitHub):
        def issue_list(self, labels=None, state=None):
            issues = self._issues
            if state is not None:
                wanted = state.upper()
                if wanted != "ALL":
                    issues = [i for i in issues if (i.get("state") or "OPEN").upper() == wanted]
            return issues

    config = replace(
        OrchestratorConfig(),
        auto_merge=replace(
            OrchestratorConfig().auto_merge,
            mergequeue_label="mergequeue",
            mergequeue_wedge_hours=24.0,
        ),
    )
    pr = {
        **_pr(
            1660,
            "OPEN",
            head_ref="agent/issue-709-stale-branch-from-merged-pr",
        ),
        "headRefOid": "sha-1660",
        "labels": [{"name": "mergequeue"}, {"name": "blocked"}],
    }
    gh = _ReconcileFakeGitHubWithIssueList(
        prs=[pr],
        issues=[
            _issue(709, [], state="CLOSED"),
            _issue(1234, [], state="OPEN"),
        ],
    )
    gh.check_runs_by_sha["sha-1660"] = [
        {
            "id": 1,
            "name": AVIATOR_CHECK_NAME,
            "status": "completed",
            "conclusion": "failure",
            "output": {},
        },
        {
            "id": 2,
            "name": "Tests passed",
            "status": "completed",
            "conclusion": "failure",
            "output": {},
        },
    ]

    drift = detect_mergequeue_wedged(gh, config, empty_state())

    assert len(drift) == 1, (
        f"expected one mergequeue_wedged drift item, got {len(drift)}: "
        f"{[(d.kind, d.issue_number, d.pr_number) for d in drift]}"
    )
    item = drift[0]
    assert item.kind == "mergequeue_wedged"
    assert item.pr_number == 1660
    assert item.issue_number is None, (
        f"stale branch name bound wedged PR #1660 to CLOSED issue #709: "
        f"linked_issue_number returned {item.issue_number}"
    )
    assert item.add_labels == (), (
        f"wedged drift for stale-branch PR should carry no escalation labels, "
        f"got add_labels={item.add_labels}"
    )
    assert item.remove_labels == ("mergequeue",)

    new_state = apply_fixes(gh, empty_state(), drift, config)

    assert (709, config.labels.human_needed) not in gh.labels_added, (
        f"apply_fixes escalated CLOSED issue #709 via gh.add_issue_label: {gh.labels_added}"
    )
    assert "709" not in new_state.get("issues", {}), (
        f"apply_fixes wrote an escalated state entry for CLOSED issue #709: "
        f"{new_state.get('issues', {})}"
    )
    assert (1660, "mergequeue") in gh.pr_labels_removed, (
        f"apply_fixes did not strip mergequeue from wedged PR #1660: {gh.pr_labels_removed}"
    )
