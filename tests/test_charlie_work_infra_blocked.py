from __future__ import annotations

from datetime import (
    UTC,
    datetime,
)
from pathlib import Path
from _fakes_github import FakeGitHub
from _review_fixtures import _required_checks_config
from _rework_dispatch_fixtures import (
    _FakeGitHubWithInfraBlockedJob,
)
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp


def test_infra_blocked_budget_failure_no_rework(tmp_path: Path) -> None:
    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _FakeGitHubWithInfraBlockedJob(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        annotations_by_check_run_id={
            9001: [
                {
                    "message": "The job was not started because your spending limit needs to be increased."
                }
            ],
        },
        jobs_by_check_run_id={
            9001: {"conclusion": "FAILURE", "steps": []},
        },
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("infra_blocked") is True
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    assert (123, config.labels.in_progress) not in fake_gh.labels_added


def test_infra_blocked_no_rework_counter_incremented(tmp_path: Path) -> None:
    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _FakeGitHubWithInfraBlockedJob(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        jobs_by_check_run_id={
            9001: {"conclusion": "FAILURE", "steps": []},
        },
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.review(456)

    state = load_state(paths.state_file)
    pr_state = state.get("prs", {}).get("456", {})
    assert pr_state.get("no_op_rework_attempts", 0) == 0
    assert pr_state.get("check_rerun_attempts", {}).get("Tests passed", 0) == 0


def test_infra_blocked_then_genuine_failure_routes_to_rework(tmp_path: Path) -> None:
    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh_infra = _FakeGitHubWithInfraBlockedJob(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        jobs_by_check_run_id={
            9001: {"conclusion": "FAILURE", "steps": []},
        },
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh_infra)
    result1 = app.review(456)
    assert result1.data.get("infra_blocked") is True

    fake_gh_real = _FakeGitHubWithInfraBlockedJob(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9002},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        jobs_by_check_run_id={
            9002: {
                "conclusion": "FAILURE",
                "steps": [
                    {"name": "Set up job", "conclusion": "SUCCESS"},
                    {"name": "Run tests", "conclusion": "FAILURE"},
                ],
            },
        },
    )
    fake_gh_real.diffs[456] = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1,1 +1,1 @@\n-old\n+new"
    )
    app2 = OrchestratorApp(tmp_path, paths, config, fake_gh_real)
    result2 = app2.review(456)

    assert result2.ok is True
    assert result2.data.get("infra_blocked") is not True


def test_infra_blocked_persistence_one_escalation_per_window(tmp_path: Path) -> None:
    from charlie_work.config import InfraBlockedConfig
    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()

    config = _required_checks_config(
        infra_blocked=InfraBlockedConfig(persistence_passes=2, escalation_window_minutes=60),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    def make_infra_blocked_fake() -> _FakeGitHubWithInfraBlockedJob:
        return _FakeGitHubWithInfraBlockedJob(
            checks=[
                {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
                {"name": "Lint & Format", "bucket": "pass"},
                {"name": "Pre-commit", "state": "SUCCESS"},
            ],
            jobs_by_check_run_id={
                9001: {"conclusion": "FAILURE", "steps": []},
            },
        )

    app1 = OrchestratorApp(tmp_path, paths, config, make_infra_blocked_fake())
    app1.review(456)
    escalated_1 = query_events(paths.state_file, kind="infra_blocked_escalated")
    assert len(escalated_1) == 0

    app2 = OrchestratorApp(tmp_path, paths, config, make_infra_blocked_fake())
    app2.review(456)
    escalated_2 = query_events(paths.state_file, kind="infra_blocked_escalated")
    assert len(escalated_2) == 1

    app3 = OrchestratorApp(tmp_path, paths, config, make_infra_blocked_fake())
    app3.review(456)
    escalated_3 = query_events(paths.state_file, kind="infra_blocked_escalated")
    assert len(escalated_3) == 1


def test_infra_blocked_multiple_prs_one_pass_no_premature_escalation(
    tmp_path: Path,
) -> None:
    from charlie_work.config import InfraBlockedConfig
    from charlie_work.instrumentation import correlation_context
    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()

    config = _required_checks_config(
        infra_blocked=InfraBlockedConfig(persistence_passes=3, escalation_window_minutes=60),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    def make_infra_blocked_fake() -> _FakeGitHubWithInfraBlockedJob:
        return _FakeGitHubWithInfraBlockedJob(
            checks=[
                {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
                {"name": "Lint & Format", "bucket": "pass"},
                {"name": "Pre-commit", "state": "SUCCESS"},
            ],
            jobs_by_check_run_id={
                9001: {"conclusion": "FAILURE", "steps": []},
            },
        )

    app = OrchestratorApp(tmp_path, paths, config, make_infra_blocked_fake())
    with correlation_context() as cid:
        app.review(456)
        app.review(456)
        app.review(456)

    repo_key = str(tmp_path)
    assert _infra_blocked_window[repo_key]["consecutive_passes"] == 1, (
        f"expected one increment for pass {cid!r}, got "
        f"{_infra_blocked_window[repo_key]['consecutive_passes']!r}"
    )
    escalated = query_events(paths.state_file, kind="infra_blocked_escalated")
    assert len(escalated) == 0, escalated

    app2 = OrchestratorApp(tmp_path, paths, config, make_infra_blocked_fake())
    with correlation_context():
        app2.review(456)
    assert _infra_blocked_window[repo_key]["consecutive_passes"] == 2
    escalated_2 = query_events(paths.state_file, kind="infra_blocked_escalated")
    assert len(escalated_2) == 0

    app3 = OrchestratorApp(tmp_path, paths, config, make_infra_blocked_fake())
    with correlation_context():
        app3.review(456)
    assert _infra_blocked_window[repo_key]["consecutive_passes"] == 3
    escalated_3 = query_events(paths.state_file, kind="infra_blocked_escalated")
    assert len(escalated_3) == 1


def test_infra_blocked_window_resets_when_pass_reviews_clear_prs(tmp_path: Path) -> None:
    from charlie_work.workflow import _infra_blocked_window

    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    repo_key = str(tmp_path)
    _infra_blocked_window[repo_key] = {
        "consecutive_passes": 2,
        "last_escalation": datetime.now(UTC),
        "last_pass_cid": "stale-cid-from-prior-pass",
    }

    result = app.loop(limit=0)

    assert len(result.data["reviews"]) >= 1
    window = _infra_blocked_window[repo_key]
    assert window["consecutive_passes"] == 0
    assert window["last_escalation"] is None
    assert window["last_pass_cid"] is None


def test_infra_blocked_window_not_reset_when_pass_reviews_zero_prs(tmp_path: Path) -> None:
    from charlie_work.workflow import _infra_blocked_window

    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = []
    fake_gh.issues = []
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    repo_key = str(tmp_path)
    prior_last_esc = datetime.now(UTC)
    _infra_blocked_window[repo_key] = {
        "consecutive_passes": 2,
        "last_escalation": prior_last_esc,
        "last_pass_cid": "stale-cid-from-prior-pass",
    }

    result = app.loop(limit=0)

    assert len(result.data["reviews"]) == 0
    window = _infra_blocked_window[repo_key]
    assert window["consecutive_passes"] == 2
    assert window["last_escalation"] == prior_last_esc
    assert window["last_pass_cid"] == "stale-cid-from-prior-pass"


def test_infra_blocked_check_infra_blocked_event_emitted(tmp_path: Path) -> None:
    from charlie_work.instrumentation import _LEVEL_BY_KIND
    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()

    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _FakeGitHubWithInfraBlockedJob(
        checks=[
            {"name": "Tests passed", "state": "FAILURE", "databaseId": 9001},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        jobs_by_check_run_id={
            9001: {"conclusion": "FAILURE", "steps": []},
        },
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.review(456)

    blocked_events = query_events(paths.state_file, kind="check_infra_blocked")
    assert len(blocked_events) == 1
    assert blocked_events[0]["payload"]["pr_number"] == 456
    assert "Tests passed" in blocked_events[0]["payload"]["checks"]
    assert _LEVEL_BY_KIND["check_infra_blocked"] == "warning"
    assert _LEVEL_BY_KIND["infra_blocked_escalated"] == "error"


def test_infra_blocked_config_parses_from_yaml(tmp_path: Path) -> None:
    from charlie_work.config import load_config

    path = tmp_path / "c.yaml"
    path.write_text(
        "auto_merge:\n"
        "  required_checks: [Tests passed]\n"
        "  infra_blocked:\n"
        "    enabled: true\n"
        "    instant_fail_seconds: 15\n"
        "    annotation_patterns: [billing exhausted, quota exceeded]\n"
        "    persistence_passes: 5\n"
        "    escalation_window_minutes: 120\n",
        encoding="utf-8",
    )
    config = load_config(path)
    cfg = config.auto_merge.infra_blocked
    assert cfg.enabled is True
    assert cfg.instant_fail_seconds == 15
    assert cfg.annotation_patterns == ("billing exhausted", "quota exceeded")
    assert cfg.persistence_passes == 5
    assert cfg.escalation_window_minutes == 120


def test_infra_blocked_does_not_shadow_cancelled_auto_rerun_path(tmp_path: Path) -> None:
    class _FakeGitHubWithInfraJobAndRerun(_FakeGitHubWithInfraBlockedJob):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.rerun_calls: list[list[str]] = []

        def run(self, args: list[str], *, json_output: bool = False, allow_failure: bool = False):  # noqa: ANN202
            if len(args) >= 2 and args[0] == "run" and args[1] == "rerun":
                self.rerun_calls.append(list(args))
                return "DRY-RUN: gh run rerun " + " ".join(args[2:])
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    from charlie_work.workflow import _infra_blocked_window

    _infra_blocked_window.clear()
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    link = "https://github.com/owner/repo/actions/runs/12345/job/67890"
    fake_gh = _FakeGitHubWithInfraJobAndRerun(
        checks=[
            {"name": "Tests passed", "state": "CANCELLED", "link": link, "databaseId": 9001},
            {"name": "Lint & Format", "bucket": "pass"},
            {"name": "Pre-commit", "state": "SUCCESS"},
        ],
        jobs_by_check_run_id={
            9001: {"conclusion": "FAILURE", "steps": []},
        },
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("infra_rerun_run_ids") == [12345]
    assert len(fake_gh.rerun_calls) == 1
    assert result.data.get("infra_blocked") is not True
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
    blocked_events = query_events(paths.state_file, kind="check_infra_blocked")
    assert len(blocked_events) == 0
