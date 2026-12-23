from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHubWithChecksAndAnnotations
from _orphan_sweep_fixtures import _dead_worker_rework_bed, _write_outcome
from _rework_dispatch_fixtures import _wg
from _host_fixtures import host_probe
from charlie_work.config import (
    AutoMergeConfig,
    DevinConfig,
    OrchestratorConfig,
    WatchdogConfig,
    WorkerRoleConfig,
)
from charlie_work.janitor import _calculate_patch_id
from charlie_work.process_utils import write_worker_terminal_status
from charlie_work.state import load_state, save_state
from charlie_work.command_result import CommandResult
from charlie_work.workflow import OrchestratorApp

_LINT = "Lint & Format"
_LINT_LINK = "https://github.com/o/r/actions/runs/5/job/77"
_LOG = "\n".join(f"noise line {i}" for i in range(80)) + "\nsrc/foo.py:3:1: E501 line too long\n"
_DIFF = """\
diff --git a/file b/file
index 0000000..1111111 100644
--- a/file
+++ b/file
@@ -1,1 +1,1 @@
-old
+new
"""


class _CiGh(FakeGitHubWithChecksAndAnnotations):
    def __init__(self, checks: list[dict[str, Any]] | None) -> None:
        super().__init__(checks=checks)
        self.checks_unavailable = False

    def pr_checks(self, number: int):
        return None if self.checks_unavailable else super().pr_checks(number)

    def actions_job(self, job_id: int) -> dict[str, Any] | None:
        return {
            "conclusion": "failure",
            "steps": [
                {"name": "Set up job", "conclusion": "success"},
                {"name": "Run ruff check", "conclusion": "failure"},
            ],
        }

    def run(self, args, *, json_output: bool = False, allow_failure: bool = False):
        if any(str(a).endswith("/logs") for a in args):
            return _LOG
        return super().run(args, json_output=json_output, allow_failure=allow_failure)


def _bed(
    tmp_path: Path,
    *,
    checks: list[dict[str, Any]],
    live_head: str = "abc123",
    decision: str = "request_changes",
    pr_state_status: str | None = None,
):
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        auto_merge=AutoMergeConfig(required_checks=(_LINT,)),
    )
    config, paths, bed_gh, _ = _dead_worker_rework_bed(
        tmp_path,
        decision=decision,
        pr_state_status=pr_state_status,
        config=config,
        janitor_green=True,
    )
    gh = _CiGh(checks)
    gh.repo_root = tmp_path
    gh.issues = bed_gh.issues
    gh.prs = bed_gh.prs
    gh.prs[0]["headRefOid"] = live_head
    gh.prs[0]["body"] = "Closes #207\n\n## Tests\nuv run --extra dev pytest -q"
    gh.diffs[100] = _DIFF
    state = load_state(paths.state_file)
    state["prs"]["100"]["reviewed_patch_id"] = _calculate_patch_id(_DIFF)
    save_state(paths.state_file, state)
    return config, paths, gh


def _bed_lint(tmp_path: Path, *, lint_red: bool, live_head: str = "abc123"):
    return _bed(
        tmp_path,
        checks=[
            {"name": _LINT, "state": "FAILURE" if lint_red else "SUCCESS", "link": _LINT_LINK}
        ],
        live_head=live_head,
    )


def _terminal_exit_zero(tmp_path: Path) -> None:
    sessions = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    write_worker_terminal_status(
        sessions / "issue-207.claude-code.terminal.json",
        pid=99999,
        exit_code=0,
        started_at=(now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ended_at=(now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        duration_seconds=300.0,
    )


_UNSET: Any = object()


def _sweep(
    tmp_path: Path,
    paths,
    config,
    gh,
    app: OrchestratorApp,
    monkeypatch,
    review: Any = _UNSET,
    record_review: Any = _UNSET,
) -> None:

    from charlie_work.workflow import _detect_and_handle_orphaned_workers

    sessions = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions,
            paths.state_file,
            config,
            gh,
            review_callback=app.review if review is _UNSET else review,
            record_review_callback=app.record_review if record_review is _UNSET else record_review,
            enrich_checks_callback=app._enrich_checks_infra_blocked,
            write_gate=_wg(paths.state_file),
        )


def _redispatch(paths) -> None:
    state = load_state(paths.state_file)
    state["issues"]["207"] = {
        **state["issues"]["207"],
        "status": "dispatched",
        "dispatched_at": "2024-01-01T00:00:00Z",
    }
    save_state(paths.state_file, state)


def _decision(paths) -> dict[str, Any]:
    return json.loads((paths.prs / "pr-100" / "review-decision.json").read_text(encoding="utf-8"))


def _assert_ci_rework_brief(paths, tmp_path: Path, app: OrchestratorApp, gh) -> None:
    changes = _decision(paths)["required_changes"]
    assert any("failing step(s): Run ruff check" in c for c in changes)
    assert any("E501 line too long" in c for c in changes)
    brief = app._write_rework_prompt(gh.prs[0], 207, "note").read_text(encoding="utf-8")
    assert "Run ruff check" in brief
    assert "E501 line too long" in brief


def test_2005_shape_merge_only_push_lint_red_reaches_rework_naming_failing_step(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True, live_head="def456")
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    assert state["issues"]["207"]["status"] == "rework_requested"
    assert state["issues"]["207"]["no_op_handled_head"] == "def456"
    assert _decision(paths)["decision"] == "request_changes"
    _assert_ci_rework_brief(paths, tmp_path, app, gh)
    kinds = [e["kind"] for e in state["events"]]
    assert "rework_no_op_ci_rework_requested" in kinds


def test_clean_exit_red_ci_records_ci_rework(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True)
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    assert state["issues"]["207"]["status"] == "rework_requested"
    _assert_ci_rework_brief(paths, tmp_path, app, gh)


def test_repeat_no_op_on_same_head_escalates_after_ci_rework(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True)
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)
    assert load_state(paths.state_file)["issues"]["207"]["status"] == "rework_requested"

    _redispatch(paths)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    entry = load_state(paths.state_file)["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    assert (207, config.labels.human_needed) in gh.labels_added


def test_ci_green_with_rebuttal_returns_to_review_once_per_head(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False)
    _terminal_exit_zero(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": False, "head_sha": "abc123", "pr_comment": "Head already fixes it."},
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    calls: list[int] = []

    def review(pr_number: int) -> CommandResult:
        calls.append(pr_number)
        return CommandResult(True, "packet", {"pr": pr_number})

    _sweep(tmp_path, paths, config, gh, app, review=review, monkeypatch=monkeypatch)
    entry = load_state(paths.state_file)["issues"]["207"]
    assert calls == [100]
    assert entry["status"] == "reviewing"

    _redispatch(paths)
    _sweep(tmp_path, paths, config, gh, app, review=review, monkeypatch=monkeypatch)
    entry = load_state(paths.state_file)["issues"]["207"]
    assert calls == [100]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    assert entry["no_op_worker_comment"] == "Head already fixes it."


def test_ci_green_rebuttal_review_refused_escalates_with_worker_comment(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False)
    _terminal_exit_zero(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": False, "head_sha": "abc123", "pr_comment": "Nothing left to fix."},
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(
        tmp_path,
        paths,
        config,
        gh,
        app,
        review=lambda n: CommandResult(False, "janitor refused", {"pr": n}),
        monkeypatch=monkeypatch,
    )
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    escalated = [e for e in state["events"] if e["kind"] == "rework_no_op_escalated"]
    assert escalated[0]["payload"]["worker_comment"] == "Nothing left to fix."


def test_stale_prior_round_outcome_is_not_quoted_in_rebuttal_or_escalation(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False)
    _terminal_exit_zero(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": True, "head_sha": "abc123", "pr_comment": "Round-2 rework pushed."},
        mtime=datetime.now(UTC) - timedelta(hours=3),
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    calls: list[int] = []

    def review(pr_number: int) -> CommandResult:
        calls.append(pr_number)
        return CommandResult(True, "packet", {"pr": pr_number})

    _sweep(tmp_path, paths, config, gh, app, review=review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert calls == []
    assert entry["status"] == "escalated"
    assert entry["no_op_worker_comment"] is None
    escalated = [e for e in state["events"] if e["kind"] == "rework_no_op_escalated"]
    assert escalated[0]["payload"]["worker_comment"] is None
    assert "Round-2" not in json.dumps(state["events"])
    assert any(k.startswith("worktree:") for k in entry["stale_evidence_reported"])


def test_fresh_terminal_record_embedding_leftover_outcome_is_not_quoted(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False)
    sessions = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    write_worker_terminal_status(
        sessions / "issue-207.claude-code.terminal.json",
        pid=99999,
        exit_code=0,
        started_at=(now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ended_at=(now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        duration_seconds=300.0,
        worker_outcome={
            "push_succeeded": True,
            "head_sha": "abc123",
            "pr_comment": "Round-2 rework pushed.",
        },
        worker_outcome_written_at=(now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    calls: list[int] = []

    def review(pr_number: int) -> CommandResult:
        calls.append(pr_number)
        return CommandResult(True, "packet", {"pr": pr_number})

    _sweep(tmp_path, paths, config, gh, app, review=review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert calls == []
    assert entry["no_op_worker_comment"] is None
    assert "Round-2" not in json.dumps(state["events"])
    assert any(k.startswith("terminal:") for k in entry["stale_evidence_reported"])


def test_fresh_outcome_after_dispatch_is_still_quoted(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False)
    _terminal_exit_zero(tmp_path)
    _write_outcome(
        paths,
        tmp_path,
        {"push_succeeded": False, "head_sha": "abc123", "pr_comment": "Fresh rebuttal."},
        mtime=datetime.now(UTC) - timedelta(minutes=2),
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(
        tmp_path,
        paths,
        config,
        gh,
        app,
        review=lambda n: CommandResult(False, "janitor refused", {"pr": n}),
        monkeypatch=monkeypatch,
    )
    state = load_state(paths.state_file)
    escalated = [e for e in state["events"] if e["kind"] == "rework_no_op_escalated"]
    assert escalated[0]["payload"]["worker_comment"] == "Fresh rebuttal."


def test_ci_green_without_rebuttal_escalates_human_needed(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False)
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    entry = load_state(paths.state_file)["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    assert (207, config.labels.human_needed) in gh.labels_added


def test_unknown_ci_state_defers_instead_of_escalating(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True)
    gh.checks_unavailable = True
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    _assert_deferred(load_state(paths.state_file)["issues"]["207"], head="abc123")


_UNSETTLED_CHECKS = (
    [{"name": _LINT, "state": "PENDING", "link": _LINT_LINK}],
    [],
    [{"name": _LINT, "state": "INFRA_BLOCKED", "link": _LINT_LINK}],
    [{"name": _LINT, "state": "CANCELLED", "link": _LINT_LINK}],
)


def _assert_deferred(entry: dict[str, Any], head: str) -> None:
    assert entry["status"] == "dispatched"
    assert entry["no_op_deferred_head"] == head
    assert entry["orphan_drift_at"]


@pytest.mark.parametrize(
    "checks",
    _UNSETTLED_CHECKS,
    ids=["pending", "missing", "infra_blocked", "infra_failed"],
)
def test_clean_exit_unsettled_ci_defers_then_disposes_when_settled(
    tmp_path: Path, checks: list[dict[str, Any]], monkeypatch
) -> None:
    config, paths, gh = _bed(tmp_path, checks=checks)
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    _assert_deferred(state["issues"]["207"], head="abc123")
    assert "rework_no_op_escalated" not in [e["kind"] for e in state["events"]]
    assert (207, config.labels.human_needed) not in gh.labels_added
    assert any(e["kind"] == "rework_no_op_deferred" for e in state["events"])

    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    _assert_deferred(state["issues"]["207"], head="abc123")
    assert len([e for e in state["events"] if e["kind"] == "rework_no_op_deferred"]) == 1

    gh.checks = [{"name": _LINT, "state": "SUCCESS", "link": _LINT_LINK}]
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)
    entry = load_state(paths.state_file)["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"


@pytest.mark.parametrize(
    "checks",
    _UNSETTLED_CHECKS,
    ids=["pending", "missing", "infra_blocked", "infra_failed"],
)
def test_head_change_unsettled_ci_defers_instead_of_escalating(
    tmp_path: Path, checks: list[dict[str, Any]], monkeypatch
) -> None:
    config, paths, gh = _bed(tmp_path, checks=checks, live_head="def456")
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(
        tmp_path,
        paths,
        config,
        gh,
        app,
        review=lambda n: CommandResult(
            False, "janitor gate blocked PR #100", {"is_no_op_rework": True}
        ),
        monkeypatch=monkeypatch,
    )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    _assert_deferred(entry, head="def456")
    assert entry["orphan_drift_fingerprint"]
    assert "rework_no_op_escalated" not in [e["kind"] for e in state["events"]]
    assert (207, config.labels.human_needed) not in gh.labels_added


def test_head_change_deferred_no_op_retries_to_ci_rework_when_ci_settles_red(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed(
        tmp_path,
        checks=[{"name": _LINT, "state": "PENDING", "link": _LINT_LINK}],
        live_head="def456",
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    review_calls: list[int] = []

    def counted_review(pr_number: int) -> CommandResult:
        review_calls.append(pr_number)
        return CommandResult(False, "janitor gate blocked PR #100", {"is_no_op_rework": True})

    _sweep(tmp_path, paths, config, gh, app, review=counted_review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    _assert_deferred(state["issues"]["207"], head="def456")
    assert review_calls == [100]

    _sweep(tmp_path, paths, config, gh, app, review=counted_review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    _assert_deferred(state["issues"]["207"], head="def456")
    assert review_calls == [100]
    assert len([e for e in state["events"] if e["kind"] == "rework_no_op_deferred"]) == 1

    gh.checks = [{"name": _LINT, "state": "FAILURE", "link": _LINT_LINK}]
    _sweep(tmp_path, paths, config, gh, app, review=counted_review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "rework_requested"
    assert entry["no_op_handled_head"] == "def456"
    assert entry["no_op_deferred_head"] is None
    assert review_calls == [100]
    _assert_ci_rework_brief(paths, tmp_path, app, gh)
    assert "rework_no_op_ci_rework_requested" in [e["kind"] for e in state["events"]]


def test_head_change_deferred_no_op_retries_to_escalation_when_ci_settles_green(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed(
        tmp_path,
        checks=[{"name": _LINT, "state": "PENDING", "link": _LINT_LINK}],
        live_head="def456",
    )
    app = OrchestratorApp(tmp_path, paths, config, gh)
    review_calls: list[int] = []

    def counted_review(pr_number: int) -> CommandResult:
        review_calls.append(pr_number)
        return CommandResult(False, "janitor gate blocked PR #100", {"is_no_op_rework": True})

    _sweep(tmp_path, paths, config, gh, app, review=counted_review, monkeypatch=monkeypatch)
    _assert_deferred(load_state(paths.state_file)["issues"]["207"], head="def456")

    _sweep(tmp_path, paths, config, gh, app, review=counted_review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    _assert_deferred(state["issues"]["207"], head="def456")
    assert review_calls == [100]
    assert len([e for e in state["events"] if e["kind"] == "rework_no_op_deferred"]) == 1

    gh.checks = [{"name": _LINT, "state": "SUCCESS", "link": _LINT_LINK}]
    _sweep(tmp_path, paths, config, gh, app, review=counted_review, monkeypatch=monkeypatch)
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    assert (207, config.labels.human_needed) in gh.labels_added
    assert review_calls == [100]
    assert len([e for e in state["events"] if e["kind"] == "rework_no_op_deferred"]) == 1


def test_clean_exit_ci_red_record_review_failure_escalates(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True)
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(
        tmp_path,
        paths,
        config,
        gh,
        app,
        record_review=lambda *a, **kw: CommandResult(False, "record refused", {}),
        monkeypatch=monkeypatch,
    )

    entry = load_state(paths.state_file)["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    assert (207, config.labels.human_needed) in gh.labels_added


def test_clean_exit_ci_red_without_record_review_callback_escalates(
    tmp_path: Path, monkeypatch
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True)
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, record_review=None, monkeypatch=monkeypatch)

    entry = load_state(paths.state_file)["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"


def test_approved_rework_clean_exit_no_op_reaches_drain(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed(
        tmp_path,
        checks=[{"name": _LINT, "state": "FAILURE", "link": _LINT_LINK}],
        decision="approved",
        pr_state_status="rework_requested",
    )
    _terminal_exit_zero(tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "rework_requested"
    assert entry["no_op_handled_head"] == "abc123"
    assert "rework_no_op_ci_rework_requested" in [e["kind"] for e in state["events"]]


def test_maintenance_lane_wires_no_op_drain_callbacks(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import patch

    from charlie_work.pass_deadline import PassDeadline, run_deadline_guarded_maintenance

    config, paths, gh = _bed_lint(tmp_path, lint_red=True)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    captured: dict[str, Any] = {}

    def fake_detect(*args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with (
        patch(
            "charlie_work.workflow._detect_and_handle_orphaned_workers",
            side_effect=fake_detect,
        ),
        host_probe(monkeypatch, alive=True),
    ):
        run_deadline_guarded_maintenance(PassDeadline(None, CommandResult), app)

    assert captured.get("review_callback") == app.review
    assert captured.get("record_review_callback") == app.record_review
    assert captured.get("enrich_checks_callback") == app._enrich_checks_infra_blocked


def _stamp_death(paths, failure_kind: str | None) -> tuple[str, str]:
    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    dispatched = datetime.fromisoformat(entry["dispatched_at"].replace("Z", "+00:00"))
    older = (dispatched - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    own = (dispatched + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["issues"]["207"] = {
        **entry,
        "redispatch_at": [older, own],
        **({"dead_worker_failure_kind": failure_kind} if failure_kind is not None else {}),
    }
    save_state(paths.state_file, state)
    return older, own


@pytest.mark.parametrize("failure_kind", ["quota_exhausted", "rate_limited"])
def test_launcher_premerge_after_throttle_death_is_exempt_not_a_no_op(
    tmp_path: Path, monkeypatch, failure_kind: str
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False, live_head="def456")
    older, _own = _stamp_death(paths, failure_kind)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    kinds = [e["kind"] for e in state["events"]]
    assert entry["status"] == "rework_requested"
    assert entry["dispatched_at"] is None
    assert entry["redispatch_at"] == [older]
    assert not entry.get("orphan_drift_fingerprint") and not entry.get("orphan_drift_at")
    assert state["prs"]["100"]["last_rework_exemption"] == "provider_throttle"
    assert state["prs"]["100"]["last_rework_was_startup_death"] is True
    assert "rework_no_op_escalated" not in kinds
    exempted = [
        e for e in state["events"] if e["kind"] == "rework_attempt_exempted_provider_throttle"
    ]
    assert [e["payload"]["source"] for e in exempted] == ["orphan_sweep_no_op_drain"]
    assert (207, config.labels.human_needed) not in gh.labels_added
    assert (207, config.labels.needs_rework) in gh.labels_added


@pytest.mark.parametrize("failure_kind", [None, "stalled"])
def test_launcher_premerge_without_throttle_death_still_escalates_no_op(
    tmp_path: Path, monkeypatch, failure_kind: str | None
) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=False, live_head="def456")
    older, own = _stamp_death(paths, failure_kind)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "rework_no_op"
    assert entry["redispatch_at"] == [older, own]
    kinds = [e["kind"] for e in state["events"]]
    assert "rework_no_op_escalated" in kinds
    assert "rework_attempt_exempted_provider_throttle" not in kinds
    assert (207, config.labels.human_needed) in gh.labels_added


def test_throttle_death_is_exempt_before_ci_is_consulted(tmp_path: Path, monkeypatch) -> None:
    config, paths, gh = _bed_lint(tmp_path, lint_red=True, live_head="def456")
    older, _own = _stamp_death(paths, "quota_exhausted")
    app = OrchestratorApp(tmp_path, paths, config, gh)
    _sweep(tmp_path, paths, config, gh, app, monkeypatch=monkeypatch)

    state = load_state(paths.state_file)
    assert state["issues"]["207"]["status"] == "rework_requested"
    assert state["issues"]["207"]["redispatch_at"] == [older]
    assert "rework_no_op_ci_rework_requested" not in [e["kind"] for e in state["events"]]
    assert not any("failing step(s)" in c for c in _decision(paths).get("required_changes", []))
