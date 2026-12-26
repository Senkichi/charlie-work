from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _janitor_routing_fixtures import _conflicting_app, _set_decision
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    ReviewConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.subprocess_runner import RunResult
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate

from _fakes_github import FakeGitHub
from _host_fixtures import host_probe


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _suppress_events_db_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    for target in (
        "charlie_work.instrumentation.log_event",
        "charlie_work.labels.log_event",
        "charlie_work.write_gate.log_event",
    ):
        monkeypatch.setattr(target, lambda *a, **k: None)


def _stub_janitor_git_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_captured(
        command: list[str] | str,
        *,
        cwd: Path | str,
        timeout_seconds: int,
        shell: bool = False,
        stdin: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> RunResult:
        argv = command if isinstance(command, list) else [command]
        if argv[:3] == ["git", "patch-id", "--stable"]:
            digest = hashlib.sha256((stdin or "").encode()).hexdigest()
            return RunResult(returncode=0, stdout=f"{digest} -\n", stderr="")
        return RunResult(returncode=1, stdout="", stderr="", error="command exited 1")

    for target in (
        "charlie_work.janitor.run_captured",
        "charlie_work.selection_wrapper.run_captured",
    ):
        monkeypatch.setattr(target, fake_run_captured)


def test_janitor_conflict_routes_to_rework_when_request_changes(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result = app.review(456)

    assert result.ok is True
    assert result.data["routed_to_rework"] is True
    assert result.data["rework_reason"] == "merge_conflict"

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert (123, app.config.labels.needs_rework) in app.gh.labels_added


def test_janitor_conflict_routes_to_rework_when_approved(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path)
    _set_decision(app, 456, "approved")

    result = app.review(456)

    assert result.ok is True
    assert result.data["routed_to_rework"] is True
    assert result.data["rework_reason"] == "merge_conflict"

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert (123, app.config.labels.needs_rework) in app.gh.labels_added


def test_janitor_conflict_attempts_count_cycles_not_passes(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path, review=ReviewConfig(max_conflict_rework_attempts=2))
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    for _ in range(3):
        wait_result = app.review(456)
        assert wait_result.ok is False
        assert "janitor gate blocked" in wait_result.message
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert state["issues"]["123"]["status"] == "rework_requested"

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)
    assert result2.ok is False
    assert "janitor gate blocked" in result2.message
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 2
    assert state["issues"]["123"]["status"] == "rework_requested"
    cycle_events = [e for e in state["events"] if e["kind"] == "janitor_rework_cycle_failed"]
    assert len(cycle_events) == 1

    app.gh.pr_head_shas[456] = "sha-cycle-3"
    result3 = app.review(456)
    assert result3.ok is False
    assert result3.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 3
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added

    escalated_events = [e for e in state["events"] if e["kind"] == "janitor_rework_escalated"]
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["reason"] == "merge_conflict"

    app.gh.pr_head_shas[456] = "sha-cycle-4"
    result4 = app.review(456)
    assert result4.data.get("pass_skipped") is True
    assert "escalated" in result4.message
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 3
    assert state["issues"]["123"]["status"] == "escalated"
    escalated_events = [e for e in state["events"] if e["kind"] == "janitor_rework_escalated"]
    assert len(escalated_events) == 1


def _force_issue_status(app: OrchestratorApp, issue_number: int, status: str | None) -> None:
    state = load_state(app.paths.state_file)
    record = {**state["issues"].get(str(issue_number), {}), "number": issue_number}
    if status is None:
        record.pop("status", None)
    else:
        record["status"] = status
    state["issues"][str(issue_number)] = record
    save_state(app.paths.state_file, state)


def test_janitor_conflict_live_session_wip_pushes_do_not_burn_attempts(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path, review=ReviewConfig(max_conflict_rework_attempts=2))
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    _force_issue_status(app, 123, "dispatched")
    for wip_head in ("sha-wip-1", "sha-wip-2", "sha-wip-3"):
        app.gh.pr_head_shas[456] = wip_head
        wip_result = app.review(456)
        assert wip_result.ok is False
        assert "janitor gate blocked" in wip_result.message

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert state["issues"]["123"]["status"] == "dispatched"
    assert (123, app.config.labels.human_needed) not in app.gh.labels_added

    _force_issue_status(app, 123, "rework_requested")
    settled_result = app.review(456)
    assert settled_result.ok is False
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 2


def test_janitor_conflict_dispatch_pending_crash_window_waits(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path)
    _set_decision(app, 456, "request_changes")
    _force_issue_status(app, 123, "dispatch_pending")

    for _ in range(3):
        result = app.review(456)
        assert result.ok is False
        assert "janitor gate blocked" in result.message

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"].get("conflict_rework_attempts", 0) == 0
    assert state["issues"]["123"]["status"] == "dispatch_pending"


def test_janitor_conflict_unknown_baseline_records_before_burning(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path)
    _set_decision(app, 456, "request_changes")
    _force_issue_status(app, 123, "rework_requested")

    app.gh.pr_head_shas[456] = "sha-settled-1"
    result1 = app.review(456)
    assert result1.ok is False
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"].get("conflict_rework_attempts", 0) == 0
    assert state["prs"]["456"]["conflict_rework_attempts_last_head"] == "sha-settled-1"

    result_wait = app.review(456)
    assert result_wait.ok is False
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"].get("conflict_rework_attempts", 0) == 0

    app.gh.pr_head_shas[456] = "sha-settled-2"
    result2 = app.review(456)
    assert result2.ok is False
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert state["prs"]["456"]["conflict_rework_attempts_last_head"] == "sha-settled-2"


def test_janitor_no_op_rework_routes_to_rework(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )
    _force_issue_status(app, 123, "reviewing")

    result = app.review(456)

    assert result.ok is True
    assert result.data["routed_to_rework"] is True
    assert result.data["rework_reason"] == "no_op_rework"

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["no_op_rework_attempts"] == 1


def test_janitor_no_op_rework_waits_while_rework_pending(tmp_path: Path) -> None:
    config = OrchestratorConfig(review=ReviewConfig(max_no_op_rework_attempts=2))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    for _ in range(4):
        result = app.review(456)
        assert result.ok is False
        assert "janitor gate blocked" in result.message

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"].get("no_op_rework_attempts", 0) == 0
    assert (123, app.config.labels.human_needed) not in app.gh.labels_added


def test_janitor_no_op_rework_cap_exceeded_escalates_with_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _suppress_events_db_writes(monkeypatch)
    _stub_janitor_git_probes(monkeypatch)
    config = OrchestratorConfig(review=ReviewConfig(max_no_op_rework_attempts=2))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    _force_issue_status(app, 123, "reviewing")
    result1 = app.review(456)
    assert result1.ok is True
    _force_issue_status(app, 123, "reviewing")
    result2 = app.review(456)
    assert result2.ok is True
    _force_issue_status(app, 123, "reviewing")
    result3 = app.review(456)

    assert result3.ok is False
    assert result3.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added


def test_janitor_conflict_with_failed_required_check_still_routes_to_conflict_rework(
    tmp_path: Path,
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed",),
            enabled=True,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubFailingCheck(FakeGitHub):
        def pr_checks(self, number: int):
            return [{"name": "Tests passed", "state": "FAILURE"}]

    fake_gh = FakeGitHubFailingCheck()
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    fake_gh.prs[0]["mergeStateStatus"] = "DIRTY"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _set_decision(app, 456, "request_changes")

    result = app.review(456)

    assert result.ok is True
    assert result.data["routed_to_rework"] is True
    assert result.data["rework_reason"] == "merge_conflict"
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1


def test_clean_janitor_pass_resets_epoch_counters(tmp_path: Path) -> None:
    app = _conflicting_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result = app.review(456)
    assert result.data["routed_to_rework"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1

    app.gh.prs[0]["mergeable"] = "MERGEABLE"
    app.gh.prs[0]["mergeStateStatus"] = "CLEAN"
    app.gh.pr_head_shas[456] = "sha-resolved"
    _force_issue_status(app, 123, "reviewing")
    clean_result = app.review(456)
    assert "janitor gate blocked" not in clean_result.message

    state = load_state(app.paths.state_file)
    pr = state["prs"]["456"]
    assert pr["conflict_rework_attempts"] == 0
    assert pr["conflict_rework_attempts_last_head"] is None
    assert pr["no_op_rework_attempts"] == 0
    assert pr["no_op_rework_attempts_last_head"] is None


def test_clean_janitor_pass_with_unknown_mergeable_preserves_conflict_epoch(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(tmp_path)
    _set_decision(app, 456, "request_changes")

    result = app.review(456)
    assert result.data["routed_to_rework"] is True

    app.gh.prs[0]["mergeable"] = "UNKNOWN"
    app.gh.prs[0]["mergeStateStatus"] = "UNKNOWN"
    app.gh.pr_head_shas[456] = "sha-maybe-resolved"
    _force_issue_status(app, 123, "reviewing")
    flap_result = app.review(456)
    assert "janitor gate blocked" not in flap_result.message

    state = load_state(app.paths.state_file)
    pr = state["prs"]["456"]
    assert pr["conflict_rework_attempts"] == 1
    assert pr["no_op_rework_attempts"] == 0


def _force_pr_status(app: OrchestratorApp, pr_number: int, status: str) -> None:
    state = load_state(app.paths.state_file)
    record = {**state["prs"].get(str(pr_number), {}), "number": pr_number}
    record["status"] = status
    state["prs"][str(pr_number)] = record
    save_state(app.paths.state_file, state)


def test_review_converges_closed_unmerged_pr_janitor_blocked(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _force_pr_status(app, 456, "janitor_blocked")

    result = app.review(456)

    assert result.ok is True
    assert result.data["closed_unmerged_converged"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "closed"


def test_review_converges_closed_unmerged_pr_rework_requested(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _force_pr_status(app, 456, "rework_requested")

    result = app.review(456)

    assert result.ok is True
    assert result.data["closed_unmerged_converged"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] == "closed"


def test_review_converges_closed_unmerged_pr_already_closed_is_idempotent(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _force_pr_status(app, 456, "janitor_blocked")

    first = app.review(456)
    assert first.ok is True
    assert first.data.get("closed_unmerged_converged") is True
    state_after_first = load_state(app.paths.state_file)
    assert state_after_first["prs"]["456"]["status"] == "closed"
    first_events = [
        e
        for e in state_after_first.get("events", [])
        if e.get("kind") == "closed_unmerged_pr_state_converged"
    ]
    assert len(first_events) == 1, "first call must emit the convergence event"

    second = app.review(456)
    assert second.ok is True
    assert second.data.get("closed_unmerged_converged") is True
    state_after_second = load_state(app.paths.state_file)
    assert state_after_second["prs"]["456"]["status"] == "closed"
    second_events = [
        e
        for e in state_after_second.get("events", [])
        if e.get("kind") == "closed_unmerged_pr_state_converged"
    ]
    assert len(second_events) == 1, (
        "second call on an already-closed PR must NOT re-emit the "
        "convergence event (idempotency guard)"
    )


def test_review_does_not_converge_merged_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "MERGED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _force_pr_status(app, 456, "reviewing")

    result = app.review(456)

    assert result.data.get("closed_unmerged_converged") is None
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] != "closed"


class _RaceClosedGitHub(FakeGitHub):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.close_pr_view = False

    def pr_list(self):
        out = []
        for pr in self.prs:
            if pr["number"] != 456:
                continue
            pr_copy = dict(pr)
            pr_copy["state"] = "OPEN"
            if pr["number"] in self.pr_head_shas:
                pr_copy["headRefOid"] = self.pr_head_shas[pr["number"]]
            out.append(pr_copy)
        return out

    def pr_view(self, number: int):
        for pr in self.prs:
            if pr["number"] == number:
                pr_copy = dict(pr)
                pr_copy["state"] = "CLOSED" if self.close_pr_view else "OPEN"
                if number in self.pr_head_shas:
                    pr_copy["headRefOid"] = self.pr_head_shas[number]
                return pr_copy
        raise ValueError(f"PR {number} not found")


def test_route_rework_candidate_to_review_does_not_flip_when_pr_closes_mid_pass(
    tmp_path: Path,
) -> None:
    import sys

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            ),
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _RaceClosedGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    fake_gh.pr_head_shas[456] = "sha-new-head"
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+second"
    )
    rework_prompt = pr_dir / "rework-prompt.md"
    rework_prompt.write_text("Fix the issues", encoding="utf-8")

    fake_gh.labels_added.clear()
    fake_gh.labels_removed.clear()

    fake_gh.close_pr_view = True

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["routed_to_review"] == []
    assert 123 in result.data["review_blocked_retry"]

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "closed"
    assert (123, app.config.labels.reviewing) not in fake_gh.labels_added

    rework_events = [e for e in state["events"] if e["kind"] == "rework_already_pushed"]
    assert len(rework_events) == 1
    assert rework_events[0]["payload"]["routed"] is False
    assert rework_events[0]["payload"]["review_ok"] is True


def test_orphan_sweep_does_not_flip_to_reviewing_when_pr_closes_mid_pass(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _RaceClosedGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+first"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    state = load_state(paths.state_file)
    state["issues"]["123"] = {
        "status": "dispatched",
        "worker_pid": 99999,
        "worker_process_start_time": 1234567890.0,
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    save_state(paths.state_file, state)

    fake_gh.pr_head_shas[456] = "sha-new-head"

    fake_gh.close_pr_view = True

    with host_probe(monkeypatch, alive=False):
        from charlie_work.workflow import _detect_and_handle_orphaned_workers

        sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)

        _detect_and_handle_orphaned_workers(
            sessions_dir,
            paths.state_file,
            config,
            fake_gh,
            write_gate=_wg(paths.state_file),
            review_callback=app.review,
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["123"]
    assert entry.get("status") == "dispatched"
    assert "orphan_drift_fingerprint" not in entry
    assert state["prs"]["456"]["status"] == "closed"

    events = state.get("events", [])
    drift_events = [e for e in events if e.get("kind") == "orphaned_worker_drift"]
    assert len(drift_events) == 0
    routed_events = [e for e in events if e.get("kind") == "orphaned_worker_routed_to_review"]
    assert len(routed_events) == 1
    assert routed_events[0]["payload"]["routed"] is False
    assert routed_events[0]["payload"]["review_ok"] is True


def test_janitor_conflict_stalled_rework_requested_escalates(tmp_path: Path) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=61)
    ).isoformat()
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = app.gh.prs[0].get("headRefOid")
    save_state(app.paths.state_file, state)

    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data["escalated"] is True
    assert result2.data["escalation_reason"] == "stalled"

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added

    stalled_events = [e for e in state["events"] if e["kind"] == "janitor_rework_stalled"]
    assert len(stalled_events) == 1
    assert stalled_events[0]["payload"]["reason"] == "merge_conflict"
    assert stalled_events[0]["payload"]["pr_number"] == 456
    assert stalled_events[0]["payload"]["issue_number"] == 123
    assert stalled_events[0]["payload"]["head_sha"] == app.gh.prs[0].get("headRefOid")
    cap_events = [e for e in state["events"] if e["kind"] == "janitor_rework_escalated"]
    assert len(cap_events) == 0


def test_janitor_conflict_stall_escalation_blocks_reentry_until_unescalated(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")

    result1 = app.review(456)
    assert result1.ok is True
    assert result1.data["routed_to_rework"] is True

    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=61)
    ).isoformat()
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = app.gh.prs[0].get("headRefOid")
    save_state(app.paths.state_file, state)

    result2 = app.review(456)
    assert result2.ok is False
    assert result2.data["escalated"] is True

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["escalation_reason"] == "conflict_rework_attempts_stall_exceeded"
    assert state["issues"]["123"]["escalation_reason"] == "conflict_rework_attempts_stall_exceeded"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1

    result3 = app.review(456)
    assert result3.ok is True
    assert result3.data.get("pass_skipped") is True
    assert result3.data.get("routed_to_rework") is not True

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["issues"]["123"]["status"] == "escalated"
    escalated_events = [e for e in state["events"] if e["kind"] == "janitor_rework_escalated"]
    assert len(escalated_events) == 0
    stalled_events = [e for e in state["events"] if e["kind"] == "janitor_rework_stalled"]
    assert len(stalled_events) == 1

    unescalate_result = app.unescalate(issue_number=123)
    assert unescalate_result.ok is True

    state = load_state(app.paths.state_file)
    assert "escalation_reason" not in state["prs"]["456"]
    assert "escalation_reason" not in state["issues"]["123"]
    assert "conflict_rework_attempts" not in state["prs"]["456"]

    _set_decision(app, 456, "request_changes")
    result4 = app.review(456)
    assert result4.ok is True
    assert result4.data["routed_to_rework"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1


def test_janitor_no_op_rework_stalled_escalates(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review=ReviewConfig(max_no_op_rework_attempts=2, rework_stall_minutes=60)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    result1 = app.review(456)
    assert result1.ok is False
    assert "janitor gate blocked" in result1.message
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"].get("no_op_rework_attempts", 0) == 0
    assert state["prs"]["456"].get("no_op_rework_attempts_stall_since") is not None

    state["prs"]["456"]["no_op_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=61)
    ).isoformat()
    save_state(app.paths.state_file, state)

    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data["escalated"] is True
    assert result2.data["escalation_reason"] == "stalled"

    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["prs"]["456"].get("no_op_rework_attempts", 0) == 0
    assert (123, app.config.labels.operator_queue) in app.gh.labels_added

    stalled_events = [e for e in state["events"] if e["kind"] == "janitor_rework_stalled"]
    assert len(stalled_events) == 1
    assert stalled_events[0]["payload"]["reason"] == "no_op_rework"


def test_janitor_conflict_stall_clock_under_threshold_still_waits(tmp_path: Path) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=5)
    ).isoformat()
    save_state(app.paths.state_file, state)

    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data.get("escalated") is not True
    assert "janitor gate blocked" in result2.message
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert (123, app.config.labels.human_needed) not in app.gh.labels_added


def test_janitor_conflict_dispatched_status_holds_stall_clock(tmp_path: Path) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    _force_issue_status(app, 123, "dispatched")
    stale_since = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = stale_since
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = state["prs"]["456"].get(
        "conflict_rework_attempts_last_head"
    )
    save_state(app.paths.state_file, state)

    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data.get("escalated") is not True
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"
    assert (123, app.config.labels.human_needed) not in app.gh.labels_added
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_since") == stale_since


def test_janitor_conflict_dispatched_status_with_head_progress_clears_stall_clock(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    _force_issue_status(app, 123, "dispatched")
    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(hours=10)
    ).isoformat()
    state["prs"]["456"]["conflict_rework_attempts_stall_head"] = state["prs"]["456"].get(
        "conflict_rework_attempts_last_head"
    )
    save_state(app.paths.state_file, state)

    app.gh.pr_head_shas[456] = "sha-wip-push"
    result2 = app.review(456)

    assert result2.ok is False
    assert result2.data.get("escalated") is not True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_since") is None
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_head") is None


def test_janitor_conflict_reconcile_status_oscillation_does_not_reset_stall_clock(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1

    result_wait = app.review(456)
    assert result_wait.ok is False
    state = load_state(app.paths.state_file)
    started_at = state["prs"]["456"].get("conflict_rework_attempts_stall_since")
    assert started_at is not None
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1

    _force_issue_status(app, 123, "reviewing")
    result_flip = app.review(456)
    assert result_flip.ok is True
    assert result_flip.data["routed_to_rework"] is True
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 2
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_since") == started_at

    result_wait2 = app.review(456)
    assert result_wait2.ok is False
    assert result_wait2.data.get("escalated") is not True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 2
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_since") == started_at

    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=61)
    ).isoformat()
    save_state(app.paths.state_file, state)
    result_final = app.review(456)
    assert result_final.ok is False
    assert result_final.data["escalated"] is True
    assert result_final.data["escalation_reason"] == "stalled"
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 2


def test_janitor_conflict_head_progress_clears_stall_clock(tmp_path: Path) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=3, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    result_wait = app.review(456)
    assert result_wait.ok is False
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_since") is not None

    app.gh.pr_head_shas[456] = "sha-cycle-2"
    result2 = app.review(456)
    assert result2.ok is False
    assert result2.data.get("escalated") is not True
    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["conflict_rework_attempts"] == 2
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_since") is None


def test_janitor_conflict_legacy_stall_since_without_head_reanchors_instead_of_escalating(
    tmp_path: Path,
) -> None:
    app = _conflicting_app(
        tmp_path,
        review=ReviewConfig(max_conflict_rework_attempts=2, rework_stall_minutes=60),
    )
    _set_decision(app, 456, "request_changes")
    result1 = app.review(456)
    assert result1.data["routed_to_rework"] is True

    state = load_state(app.paths.state_file)
    state["prs"]["456"]["conflict_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(hours=10)
    ).isoformat()
    assert "conflict_rework_attempts_stall_head" not in state["prs"]["456"]
    save_state(app.paths.state_file, state)

    before = datetime.now(UTC).replace(microsecond=0)
    result2 = app.review(456)
    after = datetime.now(UTC)

    assert result2.ok is False
    assert result2.data.get("escalated") is not True
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert (123, app.config.labels.human_needed) not in app.gh.labels_added

    new_since = state["prs"]["456"].get("conflict_rework_attempts_stall_since")
    assert new_since is not None
    reanchored_at = datetime.fromisoformat(new_since)
    assert before <= reanchored_at <= after
    assert state["prs"]["456"].get("conflict_rework_attempts_stall_head") == app.gh.prs[0].get(
        "headRefOid"
    )

    result3 = app.review(456)
    assert result3.ok is False
    assert result3.data.get("escalated") is not True


def test_janitor_no_op_rework_reconcile_status_oscillation_does_not_reset_stall_clock(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review=ReviewConfig(max_no_op_rework_attempts=2, rework_stall_minutes=60)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app.record_review(
        456, "request_changes", summary="fix A", verdict_provenance="fresh_llm_review"
    )

    result_wait = app.review(456)
    assert result_wait.ok is False
    state = load_state(app.paths.state_file)
    started_at = state["prs"]["456"].get("no_op_rework_attempts_stall_since")
    assert started_at is not None
    assert state["prs"]["456"].get("no_op_rework_attempts", 0) == 0

    _force_issue_status(app, 123, "reviewing")
    result_flip = app.review(456)
    assert result_flip.ok is True
    assert result_flip.data["routed_to_rework"] is True
    assert result_flip.data["rework_reason"] == "no_op_rework"
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["no_op_rework_attempts"] == 1
    assert state["prs"]["456"].get("no_op_rework_attempts_stall_since") == started_at

    state["prs"]["456"]["no_op_rework_attempts_stall_since"] = (
        datetime.now(UTC) - timedelta(minutes=61)
    ).isoformat()
    save_state(app.paths.state_file, state)
    result_final = app.review(456)
    assert result_final.ok is False
    assert result_final.data["escalated"] is True
    assert result_final.data["escalation_reason"] == "stalled"
