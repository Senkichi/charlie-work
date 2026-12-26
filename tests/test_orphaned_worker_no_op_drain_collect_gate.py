from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHubWithChecksAndAnnotations
from _host_fixtures import host_probe
from _orphan_sweep_fixtures import _dead_worker_rework_bed
from _rework_dispatch_fixtures import _wg
from charlie_work.collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME
from charlie_work.command_result import CommandResult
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
from charlie_work.workflow import OrchestratorApp, _detect_and_handle_orphaned_workers

_DIFF = """\
diff --git a/file b/file
index 0000000..1111111 100644
--- a/file
+++ b/file
@@ -1,1 +1,1 @@
-old
+new
"""


def test_no_op_lane_parks_collect_gate_exemption_instead_of_recording_ci_rework(
    tmp_path: Path, monkeypatch
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        watchdog=WatchdogConfig(enabled=True, stall_minutes=20),
        auto_merge=AutoMergeConfig(required_checks=(COLLECT_ONLY_GATE_CHECK_NAME,)),
    )
    config, paths, bed_gh, _ = _dead_worker_rework_bed(
        tmp_path,
        decision="request_changes",
        config=config,
        janitor_green=True,
    )
    gh = FakeGitHubWithChecksAndAnnotations(
        checks=[{"name": COLLECT_ONLY_GATE_CHECK_NAME, "state": "FAILURE"}]
    )
    gh.repo_root = tmp_path
    gh.issues = bed_gh.issues
    gh.prs = bed_gh.prs
    gh.prs[0]["body"] = "Closes #207\n\n## Tests\nuv run --extra dev pytest -q"
    gh.diffs[100] = _DIFF
    state = load_state(paths.state_file)
    state["prs"]["100"]["reviewed_patch_id"] = _calculate_patch_id(_DIFF)
    save_state(paths.state_file, state)
    label = config.labels.collect_gate_exempt
    issue_207 = next(issue for issue in gh.issues if issue["number"] == 207)
    issue_207["body"] = f"This PR intentionally retires tests and needs {label}."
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
    app = OrchestratorApp(tmp_path, paths, config, gh)
    record_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def record_review(*args: Any, **kwargs: Any) -> CommandResult:
        record_calls.append((args, kwargs))
        return CommandResult(True, "recorded", {})

    with host_probe(monkeypatch, alive=False):
        _detect_and_handle_orphaned_workers(
            sessions,
            paths.state_file,
            config,
            gh,
            review_callback=app.review,
            record_review_callback=record_review,
            enrich_checks_callback=app._enrich_checks_infra_blocked,
            write_gate=_wg(paths.state_file),
        )

    state = load_state(paths.state_file)
    entry = state["issues"]["207"]
    assert record_calls == []
    assert entry["status"] == "escalated"
    assert entry["reason_class"] == "mechanical"
    assert entry["escalation_reason"] == "collect_gate_exemption_needed"
    assert state["prs"]["100"]["status"] == "escalated"
    assert (207, config.labels.operator_queue) in gh.labels_added
    assert (207, config.labels.needs_rework) not in gh.labels_added
    assert (207, config.labels.human_needed) not in gh.labels_added
    kinds = [event["kind"] for event in state["events"]]
    assert "rework_no_op_ci_rework_requested" not in kinds
    assert "rework_no_op_escalated" not in kinds
    escalated = [
        event for event in state["events"] if event["kind"] == "review_dispatch_escalated"
    ]
    assert [event["payload"]["reason"] for event in escalated] == ["collect_gate_exemption_needed"]
