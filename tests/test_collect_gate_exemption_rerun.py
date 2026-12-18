"""Collect-only gate exemption rerun handling at the janitor CI-failure gate."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from _fakes_github_rerun import FakeGitHubWithRerunCapture
from charlie_work.collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME
from charlie_work.config import AutoMergeConfig, LabelConfig, OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp

_RUN_ID = 12345
_JOB_ID = 67890
_HEAD = "sha-abc123"
_EXEMPT_LABEL = "custom-collect-exempt"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _config() -> OrchestratorConfig:
    return OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=(COLLECT_ONLY_GATE_CHECK_NAME,),
            enabled=True,
        ),
        labels=LabelConfig(collect_gate_exempt=_EXEMPT_LABEL),
    )


def _app(
    tmp_path: Path,
    *,
    label_on_pr: bool,
    label_applied_at: datetime,
    run_started_at: datetime,
    run_status: str = "completed",
    run_conclusion: str | None = "failure",
) -> tuple[OrchestratorApp, FakeGitHubWithRerunCapture, object]:
    config = _config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = f"https://github.com/owner/repo/actions/runs/{_RUN_ID}/job/{_JOB_ID}"
    fake = FakeGitHubWithRerunCapture(
        checks=[
            {
                "name": COLLECT_ONLY_GATE_CHECK_NAME,
                "state": "FAILURE",
                "link": link,
            }
        ],
        workflow_runs=[
            {
                "id": _RUN_ID,
                "status": run_status,
                "conclusion": run_conclusion,
                "run_started_at": _stamp(run_started_at),
            }
        ],
    )
    fake.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    if label_on_pr:
        fake.prs[0]["labels"] = [{"name": _EXEMPT_LABEL}]
    timeline_events = {
        456: [
            {
                "event": "labeled",
                "created_at": _stamp(label_applied_at),
                "label": {"name": _EXEMPT_LABEL, "color": "ededed"},
            }
        ]
    }
    fake.issue_timeline_events = lambda number: list(timeline_events.get(number, []))
    return OrchestratorApp(tmp_path, paths, config, fake), fake, paths


def _stale_times() -> tuple[datetime, datetime]:
    started = datetime.now(UTC) - timedelta(hours=2)
    return started, started + timedelta(minutes=20)


def test_stale_exempted_collect_gate_requests_one_rerun_without_rework(
    tmp_path: Path,
) -> None:
    started, applied = _stale_times()
    app, fake, paths = _app(
        tmp_path, label_on_pr=True, label_applied_at=applied, run_started_at=started
    )

    result = app.review(456)

    assert result.ok is False
    assert result.data["collect_gate_exemption_rerun"] is True
    assert fake.rerun_calls == [["run", "rerun", str(_RUN_ID), "--failed"]]
    events = query_events(paths.state_file, kind="collect_gate_exemption_rerun_triggered")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["run_id"] == _RUN_ID
    assert payload["pr_number"] == 456
    assert payload["head_sha"] == _HEAD
    assert payload["label"] == _EXEMPT_LABEL

    state = load_state(paths.state_file)
    pr_state = state["prs"]["456"]
    assert pr_state.get("decision") != "request_changes"
    assert pr_state.get("status") != "rework_requested"
    assert state.get("issues", {}).get("123", {}).get("status") != "rework_requested"
    assert not (paths.prs / "pr-456" / "review-decision.json").exists()
    reruns = pr_state["collect_gate_exemption_reruns"][_HEAD]
    assert len(reruns) == 1
    assert next(iter(reruns.values()))["run_id"] == _RUN_ID
    assert pr_state["check_rerun_attempts"] == {_HEAD: {COLLECT_ONLY_GATE_CHECK_NAME: [_RUN_ID]}}


def test_exemption_rerun_still_in_progress_requests_nothing_more(tmp_path: Path) -> None:
    started, applied = _stale_times()
    app, fake, paths = _app(
        tmp_path, label_on_pr=True, label_applied_at=applied, run_started_at=started
    )
    first = app.review(456)
    assert first.ok is False
    assert len(fake.rerun_calls) == 1

    fake.workflow_runs = [
        {
            "id": _RUN_ID,
            "status": "in_progress",
            "conclusion": None,
            "run_started_at": _stamp(applied + timedelta(minutes=1)),
        }
    ]
    second = app.review(456)

    assert second.ok is False
    assert second.data["collect_gate_exemption_rerun_in_progress"] is True
    assert len(fake.rerun_calls) == 1
    assert len(query_events(paths.state_file, kind="collect_gate_exemption_rerun_triggered")) == 1
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("decision") != "request_changes"
    assert not (paths.prs / "pr-456" / "review-decision.json").exists()


def test_failed_exemption_rerun_is_an_ordinary_ci_failure_without_another_rerun(
    tmp_path: Path,
) -> None:
    started, applied = _stale_times()
    app, fake, paths = _app(
        tmp_path, label_on_pr=True, label_applied_at=applied, run_started_at=started
    )
    first = app.review(456)
    assert first.ok is False
    assert len(fake.rerun_calls) == 1

    fake.workflow_runs = [
        {
            "id": _RUN_ID,
            "status": "completed",
            "conclusion": "failure",
            "run_started_at": _stamp(applied + timedelta(minutes=1)),
        }
    ]
    second = app.review(456)

    assert second.ok is True
    assert len(fake.rerun_calls) == 1
    assert len(query_events(paths.state_file, kind="collect_gate_exemption_rerun_triggered")) == 1
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert state["prs"]["456"]["request_changes_count"] == 1
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["summary"] == f"CI failed on {COLLECT_ONLY_GATE_CHECK_NAME}; push a fix"


def test_failed_collect_gate_without_exemption_label_keeps_ordinary_ci_behavior(
    tmp_path: Path,
) -> None:
    started, applied = _stale_times()
    app, fake, paths = _app(
        tmp_path, label_on_pr=False, label_applied_at=applied, run_started_at=started
    )

    first = app.review(456)
    assert first.ok is False
    assert len(fake.rerun_calls) == 1
    second = app.review(456)

    assert second.ok is True
    assert len(fake.rerun_calls) == 1
    assert query_events(paths.state_file, kind="collect_gate_exemption_rerun_triggered") == []
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"


def test_collect_gate_run_started_after_label_keeps_ordinary_ci_behavior(
    tmp_path: Path,
) -> None:
    started, applied = _stale_times()
    started = applied + timedelta(minutes=1)
    app, fake, paths = _app(
        tmp_path, label_on_pr=True, label_applied_at=applied, run_started_at=started
    )

    first = app.review(456)
    assert first.ok is False
    assert len(fake.rerun_calls) == 1
    second = app.review(456)

    assert second.ok is True
    assert len(fake.rerun_calls) == 1
    assert query_events(paths.state_file, kind="collect_gate_exemption_rerun_triggered") == []
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
