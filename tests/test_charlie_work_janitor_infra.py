from __future__ import annotations

import json
from pathlib import Path

from _review_fixtures import _required_checks_config
from charlie_work.paths import RuntimePaths, runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github_rerun import FakeGitHubWithRerunCapture


def test_janitor_required_check_rerun_api_error_falls_through_to_rework(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        rerun_ok=False,
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["decision"] == "request_changes"
    assert "check_rerun_attempts" not in state["prs"]["456"]
    assert any(event["kind"] == "flake_rerun_failed" for event in state.get("events", []))


def test_janitor_required_check_rerun_refused_while_sibling_running_defers_to_next_pass(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fixture = Path(__file__).parent / "fixtures" / "gh_run_rerun_already_running.json"
    rerun_error = json.loads(fixture.read_text(encoding="utf-8"))["error"]
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        rerun_ok=False,
        rerun_error=rerun_error,
    )
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("already_running") is True
    assert result.data.get("rerun_run_ids") == [12345]
    assert fake_gh.rerun_calls == [["run", "rerun", "12345", "--failed"]]
    state = load_state(paths.state_file)
    assert "check_rerun_attempts" not in state["prs"].get("456", {})
    assert "decision" not in state["prs"].get("456", {})
    assert "request_changes_count" not in state["prs"].get("456", {})
    assert state.get("issues", {}).get("123", {}).get("status") != "rework_requested"
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    assert any(event["kind"] == "flake_rerun_failed" for event in state.get("events", []))


def test_janitor_infra_failed_first_cancel_triggers_rerun_without_failed_flag(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "CANCELLED", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 1
    assert fake_gh.rerun_calls[0] == ["run", "rerun", "12345"]
    assert "--failed" not in fake_gh.rerun_calls[0]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }
    assert any(event["kind"] == "infra_rerun_triggered" for event in state.get("events", []))
    assert (123, config.labels.human_needed) not in fake_gh.labels_added
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    assert "123" not in state.get("issues", {})


def test_janitor_infra_failed_cap_exhausted_escalates_to_operator_queue(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "CANCELLED", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is False
    assert result1.data.get("infra_rerun_run_ids") == [12345]

    result2 = app.review(456)
    assert result2.ok is False
    assert result2.data.get("infra_rerun_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 2

    result3 = app.review(456)
    assert result3.ok is False
    assert result3.data.get("infra_escalated") is True
    assert len(fake_gh.rerun_calls) == 2
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "infra_rerun_cap_exceeded"
    assert state["issues"]["123"]["reason_class"] == "mechanical"
    assert state["prs"]["456"]["status"] == "escalated"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert any(event["kind"] == "infra_rerun_escalated" for event in state.get("events", []))


def test_janitor_infra_failed_rerun_api_error_does_not_consume_attempt_or_escalate(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "CANCELLED", "link": link},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        rerun_ok=False,
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    state = load_state(paths.state_file)
    assert "infra_rerun_attempts" not in state["prs"].get("456", {})
    assert any(event["kind"] == "infra_rerun_failed" for event in state.get("events", []))
    assert "123" not in state.get("issues", {})
    assert (123, config.labels.human_needed) not in fake_gh.labels_added


def test_janitor_mixed_genuine_failure_and_infra_failure_routes_to_rework_not_infra_rerun(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {"name": "Tests passed", "state": "FAILURE"},
            {"name": "Lint & Format", "state": "CANCELLED"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ]
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert len(fake_gh.rerun_calls) == 0
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    failures = state["prs"]["456"]["janitor_failures"]
    assert any("Tests passed" in f for f in failures)
    assert any("infrastructure" in f.lower() and "Lint & Format" in f for f in failures)
    assert "123" not in state.get("issues", {})


_CANCELLED_CHECKS = [
    {
        "name": "Tests passed",
        "state": "CANCELLED",
        "link": "https://github.com/owner/repo/actions/runs/12345/job/67890",
    },
    {"name": "Lint & Format", "bucket": "pass"},
    {"name": "Pre-commit", "state": "SUCCESS"},
]


def _already_running_error() -> str:
    fixture = Path(__file__).parent / "fixtures" / "gh_run_rerun_already_running.json"
    return json.loads(fixture.read_text(encoding="utf-8"))["error"]


def _deferred_marker(paths: RuntimePaths) -> dict:
    return (
        load_state(paths.state_file).get("prs", {}).get("456", {}).get("infra_rerun_deferred")
        or {}
    )


def test_janitor_infra_rerun_refused_already_running_defers_then_follows_up_on_terminal(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("already_running") is True
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert result.data.get("infra_rerun_deferred_run_ids") == [12345]
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]]
    assert fake_gh.workflow_runs_calls == []
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_deferred"] == {"sha-abc123": [12345]}
    assert "infra_rerun_attempts" not in state["prs"]["456"]
    infra_failed_events = [e for e in state.get("events", []) if e["kind"] == "infra_rerun_failed"]
    assert len(infra_failed_events) == 1
    assert infra_failed_events[0]["payload"]["deferred_run_ids"] == [12345]
    assert "decision" not in state["prs"]["456"]
    assert state["prs"]["456"].get("status") != "janitor_blocked"
    assert state.get("issues", {}).get("123", {}).get("status") != "escalated"
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added

    fake_gh.workflow_runs = [{"id": 12345, "status": "in_progress", "conclusion": None}]
    result = app.review(456)

    assert result.ok is False
    assert result.data.get("already_running") is True
    assert result.data.get("infra_rerun_deferred_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 1
    assert fake_gh.workflow_runs_calls == ["sha-abc123"]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_deferred"] == {"sha-abc123": [12345]}
    assert len([e for e in state.get("events", []) if e["kind"] == "infra_rerun_failed"]) == 1

    fake_gh.workflow_runs = [{"id": 12345, "status": "completed", "conclusion": "cancelled"}]
    fake_gh.rerun_ok = True
    result = app.review(456)

    assert result.ok is False
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert fake_gh.rerun_calls == [
        ["run", "rerun", "12345"],
        ["run", "rerun", "12345"],
    ]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }
    assert state["prs"]["456"]["infra_rerun_deferred"] == {}
    assert len([e for e in state.get("events", []) if e["kind"] == "infra_rerun_triggered"]) == 1


def test_janitor_infra_rerun_deferred_follow_up_stays_under_attempt_cap(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.review(456)
    fake_gh.workflow_runs = [{"id": 12345, "status": "completed", "conclusion": "cancelled"}]
    fake_gh.rerun_ok = True
    app.review(456)
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }

    app.review(456)
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]] * 3
    assert len(fake_gh.workflow_runs_calls) == 1
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 2}}
    }

    result = app.review(456)
    assert result.ok is False
    assert result.data.get("infra_escalated") is True
    assert len(fake_gh.rerun_calls) == 3
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "infra_rerun_cap_exceeded"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added


def test_janitor_infra_rerun_deferred_genuine_error_clears_deferral(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.review(456)

    fake_gh.workflow_runs = [{"id": 12345, "status": "completed", "conclusion": "cancelled"}]
    fake_gh.rerun_error = "This workflow run cannot be retried"
    app.review(456)

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_deferred"] == {}
    assert "infra_rerun_attempts" not in state["prs"]["456"]
    assert len([e for e in state.get("events", []) if e["kind"] == "infra_rerun_failed"]) == 2
    assert len(fake_gh.rerun_calls) == 2

    fake_gh.rerun_ok = True
    app.review(456)
    assert len(fake_gh.workflow_runs_calls) == 1
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]] * 3
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }


def test_janitor_infra_rerun_deferred_probe_failure_fails_open_to_rerun(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.review(456)
    app.review(456)

    assert len(fake_gh.rerun_calls) == 2
    assert len(fake_gh.workflow_runs_calls) == 1
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_deferred"] == {"sha-abc123": [12345]}


def test_janitor_infra_rerun_mixed_defer_and_dispatch_unwinds_skipped_attempt(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {
                "name": "Tests passed",
                "state": "CANCELLED",
                "link": "https://github.com/owner/repo/actions/runs/12345/job/67890",
            },
            {
                "name": "Lint & Format",
                "state": "CANCELLED",
                "link": "https://github.com/owner/repo/actions/runs/67890/job/11111",
            },
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        workflow_runs=[{"id": 12345, "status": "in_progress", "conclusion": None}],
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "infra_rerun_deferred": {"sha-abc123": [12345]},
        "infra_rerun_attempts": {"sha-abc123": {"Tests passed": {"12345": 1}}},
    }
    save_state(paths.state_file, state)

    result = app.review(456)

    assert result.ok is False
    assert fake_gh.rerun_calls == [["run", "rerun", "67890"]]
    assert fake_gh.workflow_runs_calls == ["sha-abc123"]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {
            "Tests passed": {"12345": 1},
            "Lint & Format": {"67890": 1},
        }
    }
    assert state["prs"]["456"]["infra_rerun_deferred"] == {"sha-abc123": [12345]}

    fake_gh.workflow_runs = [{"id": 12345, "status": "completed", "conclusion": "cancelled"}]
    result = app.review(456)

    assert result.data.get("infra_rerun_run_ids") == [12345, 67890]
    assert result.data.get("infra_escalated") is not True
    assert fake_gh.rerun_calls[-2:] == [
        ["run", "rerun", "12345"],
        ["run", "rerun", "67890"],
    ]
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {
            "Tests passed": {"12345": 2},
            "Lint & Format": {"67890": 2},
        }
    }

    result = app.review(456)
    assert result.data.get("infra_escalated") is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["escalation_reason"] == "infra_rerun_cap_exceeded"


def test_janitor_infra_rerun_deferred_absent_from_probe_fails_open(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=list(_CANCELLED_CHECKS),
        rerun_ok=False,
        rerun_error=_already_running_error(),
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.review(456)
    assert _deferred_marker(paths) == {"sha-abc123": [12345]}

    fake_gh.workflow_runs = [{"id": 99999, "status": "in_progress", "conclusion": None}]
    result = app.review(456)

    assert result.ok is False
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]] * 2
    assert fake_gh.workflow_runs_calls == ["sha-abc123"]
    assert _deferred_marker(paths) == {"sha-abc123": [12345]}


def test_janitor_infra_rerun_deferred_marker_for_old_head_does_not_defer(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(checks=list(_CANCELLED_CHECKS))
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "infra_rerun_deferred": {"sha-superseded": [12345]},
    }
    save_state(paths.state_file, state)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert fake_gh.rerun_calls == [["run", "rerun", "12345"]]
    assert fake_gh.workflow_runs_calls == []
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_attempts"] == {
        "sha-abc123": {"Tests passed": {"12345": 1}}
    }
    assert state["prs"]["456"]["infra_rerun_deferred"] == {}


def test_janitor_infra_rerun_quiet_pass_prunes_stale_deferred_ids(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithRerunCapture(
        checks=[
            {
                "name": "Tests passed",
                "state": "CANCELLED",
                "link": "https://github.com/owner/repo/actions/runs/12345/job/67890",
            },
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        workflow_runs=[{"id": 12345, "status": "in_progress", "conclusion": None}],
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "infra_rerun_deferred": {"sha-abc123": [12345, 67890]},
    }
    save_state(paths.state_file, state)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("already_running") is True
    assert result.data.get("infra_rerun_deferred_run_ids") == [12345]
    assert fake_gh.rerun_calls == []
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["infra_rerun_deferred"] == {"sha-abc123": [12345]}
    assert not [e for e in state.get("events", []) if e["kind"] == "infra_rerun_failed"]
