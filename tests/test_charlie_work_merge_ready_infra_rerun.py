from __future__ import annotations

import json
from pathlib import Path

from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github_rerun import FakeGitHubWithRerunCapture
from _review_fixtures import _required_checks_config
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp

_RUN_LINK = "https://github.com/owner/repo/actions/runs/12345/job/67890"

_CANCELLED_CHECKS = [
    {"name": "Tests passed", "state": "CANCELLED", "link": _RUN_LINK},
    {"name": "Lint & Format", "bucket": "pass"},
    {"name": "Pre-commit", "state": "SUCCESS"},
]


def _merge_ready_app(
    tmp_path: Path,
    fake_gh: FakeGitHubWithRerunCapture,
    *,
    decision_payload: dict | None = None,
):
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    decision_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            decision_payload or {"decision": "approved", "reviewed_head_sha": "sha-abc123"}
        ),
        encoding="utf-8",
    )
    return app, config, paths


def _events(paths, kind: str) -> list[dict]:
    return [e for e in load_state(paths.state_file).get("events", []) if e["kind"] == kind]


def _infra_rerun_events(paths) -> list[dict]:
    return [
        e
        for e in load_state(paths.state_file).get("events", [])
        if str(e.get("kind") or "").startswith("infra_rerun")
    ]


def test_merge_ready_infra_cancelled_check_triggers_rerun(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merged"] is False
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]]
    assert "--failed" not in fake_gh.rerun_calls[0]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }
    assert len(_events(paths, "infra_rerun_triggered")) == 1
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    assert fake_gh.merged == []
    assert "123" not in state.get("issues", {})


def test_merge_ready_infra_cap_exhausted_escalates_then_stays_terminal(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)

    r1 = app.merge_ready(456)
    assert r1.data.get("infra_rerun_run_ids") == [12345]
    r2 = app.merge_ready(456)
    assert r2.data.get("infra_rerun_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 2

    r3 = app.merge_ready(456)
    assert r3.ok is True
    assert r3.data.get("infra_escalated") is True
    assert r3.data["can_merge"] is False
    assert len(fake_gh.rerun_calls) == 2
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "infra_rerun_cap_exceeded"
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert state["prs"]["456"]["status"] == "escalated"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert len(_events(paths, "infra_rerun_escalated")) == 1

    app.merge_ready(456)
    assert len(fake_gh.rerun_calls) == 2
    assert len(_events(paths, "infra_rerun_escalated")) == 1


def test_merge_ready_infra_rerun_api_error_does_not_consume_attempt(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS), rerun_ok=False)
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert len(fake_gh.rerun_calls) == 1
    state = load_state(paths.state_file)
    assert "infra_rerun_attempts" not in state["prs"].get("456", {})
    assert len(_events(paths, "infra_rerun_failed")) == 1
    assert not _events(paths, "infra_rerun_escalated")
    assert state.get("issues", {}).get("123", {}).get("status") != "escalated"
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added


def test_merge_ready_infra_unparseable_run_id_escalates_immediately(tmp_path: Path) -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": "https://external.ci/run"},
        {"name": "Lint & Format", "bucket": "pass"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    fake_gh = FakeGitHubWithRerunCapture(checks=checks)
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.ok is True
    assert result.data.get("infra_escalated") is True
    assert fake_gh.rerun_calls == []
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert len(_events(paths, "infra_rerun_escalated")) == 1


def test_merge_ready_infra_co_occurring_genuine_failure_does_not_rerun(
    tmp_path: Path,
) -> None:
    checks = [
        {"name": "Tests passed", "state": "FAILURE"},
        {"name": "Lint & Format", "state": "CANCELLED", "link": _RUN_LINK},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    fake_gh = FakeGitHubWithRerunCapture(checks=checks)
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.data["can_merge"] is False
    assert fake_gh.rerun_calls == []
    assert not _events(paths, "infra_rerun_triggered")
    assert not _events(paths, "infra_rerun_escalated")


def test_merge_ready_infra_failed_alongside_pending_check_still_reruns(
    tmp_path: Path,
) -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _RUN_LINK},
        {"name": "Lint & Format", "state": "PENDING"},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    fake_gh = FakeGitHubWithRerunCapture(checks=checks)
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]]
    assert len(_events(paths, "infra_rerun_triggered")) == 1
    assert result.data.get("infra_rerun_run_ids") == [12345]


def test_merge_ready_infra_blocked_check_does_not_rerun_or_escalate(tmp_path: Path) -> None:
    class _InfraBlockedWithRerun(FakeGitHubWithRerunCapture):
        def __init__(self, checks, jobs):
            super().__init__(checks=checks)
            self._jobs = jobs

        def actions_job(self, job_id):
            return self._jobs.get(job_id)

    fake_gh = _InfraBlockedWithRerun(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
            {"name": "Lint & Format", "state": "CANCELLED", "link": _RUN_LINK},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        jobs={9001: {"conclusion": "FAILURE", "steps": []}},
    )
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.data["can_merge"] is False
    assert fake_gh.rerun_calls == []
    assert _infra_rerun_events(paths) == []
    state = load_state(paths.state_file)
    assert state.get("issues", {}).get("123", {}).get("status") != "escalated"


def test_merge_ready_infra_already_escalated_issue_skips_lane(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)
    state = load_state(paths.state_file)
    state["issues"]["123"] = {
        "status": "escalated",
        "escalation_reason": "watchdog_redispatch_cap",
        "reason_class": "mechanical",
    }
    state["prs"]["456"] = {"status": "escalated"}
    save_state(paths.state_file, state)

    result = app.merge_ready(456)

    assert fake_gh.rerun_calls == []
    assert not _events(paths, "infra_rerun_triggered")
    assert not _events(paths, "infra_rerun_escalated")
    assert result.data["can_merge"] is False


def test_merge_ready_infra_failed_pass_does_not_double_count_failed_attempts(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    app.merge_ready(456)

    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("consecutive_failed_merge_attempts", 0) == 0


def test_merge_ready_infra_unapproved_verdict_does_not_rerun(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    app, _config, paths = _merge_ready_app(
        tmp_path,
        fake_gh,
        decision_payload={
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        },
    )

    result = app.merge_ready(456)

    assert result.data["can_merge"] is False
    assert fake_gh.rerun_calls == []
    assert _infra_rerun_events(paths) == []


def test_merge_ready_infra_sync_failed_does_not_rerun(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.data["can_merge"] is False
    assert result.data["merge_conflict"] is True
    assert fake_gh.rerun_calls == []
    assert _infra_rerun_events(paths) == []


def test_merge_ready_infra_draft_pr_does_not_rerun(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    fake_gh.prs[0]["isDraft"] = True
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.data["can_merge"] is False
    assert fake_gh.rerun_calls == []
    assert _infra_rerun_events(paths) == []


def test_merge_ready_infra_unlinked_pr_does_not_rerun(tmp_path: Path) -> None:
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    fake_gh.prs[0]["headRefName"] = "feature/unlinked-cleanup"
    fake_gh.prs[0]["title"] = "Improve search"
    fake_gh.prs[0]["body"] = "Routine cleanup."
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.data["issue"] is None
    assert result.data["can_merge"] is False
    assert fake_gh.rerun_calls == []
    assert _infra_rerun_events(paths) == []


def test_merge_ready_infra_missing_required_check_does_not_rerun(tmp_path: Path) -> None:
    checks = [
        {"name": "Tests passed", "state": "CANCELLED", "link": _RUN_LINK},
        {"name": "Pre-commit", "state": "SUCCESS"},
    ]
    fake_gh = FakeGitHubWithRerunCapture(checks=checks)
    app, _config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.data["can_merge"] is False
    assert result.data["checks"]["missing"] == ("Lint & Format",)
    assert fake_gh.rerun_calls == []
    assert _infra_rerun_events(paths) == []


def _already_running_error() -> str:
    fixture = Path(__file__).parent / "fixtures" / "gh_run_rerun_already_running.json"
    return json.loads(fixture.read_text(encoding="utf-8"))["error"]


def test_merge_ready_infra_rerun_refused_already_running_defers_then_follows_up(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)

    result = app.merge_ready(456)

    assert result.ok is True
    assert result.data["can_merge"] is False
    assert result.data["merged"] is False
    assert result.data.get("already_running") is True
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert result.data.get("infra_rerun_deferred_run_ids") == [12345]
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]]
    assert fake_gh.workflow_runs_calls == []
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_deferred"] == {"sha-abc123": [12345]}
    assert "infra_rerun_attempts" not in state["prs"]["456"]
    assert state["prs"]["456"].get("consecutive_failed_merge_attempts", 0) == 0
    assert len(_events(paths, "infra_rerun_failed")) == 1
    assert not _events(paths, "merge_failed_attempt_alarm")
    assert state.get("issues", {}).get("123", {}).get("status") != "escalated"

    fake_gh.workflow_runs = [{"id": 12345, "status": "in_progress", "conclusion": None}]
    result = app.merge_ready(456)

    assert result.ok is True
    assert result.data.get("already_running") is True
    assert len(fake_gh.rerun_calls) == 1
    assert fake_gh.workflow_runs_calls == ["sha-abc123"]
    assert len(_events(paths, "infra_rerun_failed")) == 1
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("consecutive_failed_merge_attempts", 0) == 0

    fake_gh.workflow_runs = [{"id": 12345, "status": "completed", "conclusion": "cancelled"}]
    fake_gh.rerun_ok = True
    result = app.merge_ready(456)

    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]] * 2
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }
    assert state["prs"]["456"]["infra_rerun_deferred"] == {}
    assert len(_events(paths, "infra_rerun_triggered")) == 1
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added


def test_merge_ready_infra_rerun_deferred_follow_up_still_escalates_at_cap(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app, config, paths = _merge_ready_app(tmp_path, fake_gh)

    app.merge_ready(456)
    fake_gh.workflow_runs = [{"id": 12345, "status": "completed", "conclusion": "cancelled"}]
    fake_gh.rerun_ok = True
    app.merge_ready(456)
    app.merge_ready(456)
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]] * 3

    result = app.merge_ready(456)
    assert result.data.get("infra_escalated") is True
    assert len(fake_gh.rerun_calls) == 3
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "infra_rerun_cap_exceeded"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
