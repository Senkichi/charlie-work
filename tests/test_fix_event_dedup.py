from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from charlie_work.config import DevinConfig, OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub, FakeGitHubWithChecks, FakeGitHubWithMissingRequiredAndRuns
from _review_fixtures import _required_checks_config


@pytest.fixture(autouse=True)
def _no_prompt_template_drift_rescan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "charlie_work.workflow.check_prompt_template_drift",
        lambda config, *, search_dirs=(): [],
    )


def _events(state, kind: str) -> list[dict]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


class FakeGitHubWithBlockers(FakeGitHub):
    def __init__(
        self, blocker_body: str = "Blocked by #743", open_blockers: set[int] | None = None
    ):
        super().__init__()
        self._open_blockers = open_blockers if open_blockers is not None else {743}
        self.issues = [
            {
                "number": 752,
                "title": "Dependent issue",
                "url": "https://example.test/issues/752",
                "body": blocker_body,
                "labels": [{"name": "automated-ready"}],
                "state": "OPEN",
            },
            {
                "number": 743,
                "title": "Blocker issue",
                "url": "https://example.test/issues/743",
                "body": "Foundation work",
                "labels": [],
                "state": "OPEN",
            },
        ]

    def issue_list(self, labels=None, state=None):
        if isinstance(labels, str):
            ready_label = labels
            return [
                issue
                for issue in self.issues
                if ready_label in [label["name"] for label in issue.get("labels", [])]
            ]
        elif labels:
            return [
                issue
                for issue in self.issues
                if any(
                    label in [label_obj["name"] for label_obj in issue.get("labels", [])]
                    for label in labels
                )
            ]
        return self.issues

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
        return self._open_blockers & set(issue_numbers)


def _blocked_app(tmp_path: Path, **kwargs) -> OrchestratorApp:
    config = OrchestratorConfig(devin=DevinConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithBlockers(**kwargs)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.gh.prs[0]["state"] = "CLOSED"
    return app


def test_dispatch_skip_blocked_emits_once_then_silent_until_content_changes(
    tmp_path: Path,
) -> None:
    app = _blocked_app(tmp_path)

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_skip_blocked")) == 1

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_skip_blocked")) == 1

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_skip_blocked")) == 1

    app.gh.issues[0]["body"] = "Blocked by #743, #744"
    app.gh.issues.append(
        {
            "number": 744,
            "title": "Second blocker",
            "url": "https://example.test/issues/744",
            "body": "More foundation work",
            "labels": [],
            "state": "OPEN",
        }
    )
    app.gh._open_blockers = {743, 744}

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_skip_blocked")) == 2
    assert state["issues"]["752"]["last_skip_blocked_blockers"] == [743, 744]


def test_janitor_gate_emits_once_then_silent_until_failures_change(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubWithChecks()
    fake_gh.prs[0]["headRefName"] = "misc/fix-search"
    fake_gh.prs[0]["title"] = "fix search"
    fake_gh.prs[0]["body"] = "No issue reference here."
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is False
    state = load_state(app.paths.state_file)
    assert len(_events(state, "janitor_gate")) == 1
    first_failures = state["prs"]["456"]["janitor_failures"]

    result2 = app.review(456)
    assert result2.ok is False
    state = load_state(app.paths.state_file)
    assert len(_events(state, "janitor_gate")) == 1

    app.review(456)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "janitor_gate")) == 1

    fake_gh.prs[0]["mergeStateStatus"] = "DIRTY"
    result4 = app.review(456)
    assert result4.ok is False
    state = load_state(app.paths.state_file)
    assert len(_events(state, "janitor_gate")) == 2
    assert state["prs"]["456"]["janitor_failures"] != first_failures


def test_ci_run_never_created_emitted_once_per_head_with_control(tmp_path: Path) -> None:
    config = _required_checks_config(ci_run_never_created_grace_minutes=5)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    stale_updated_at = (
        (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    )

    fake_gh = FakeGitHubWithMissingRequiredAndRuns(runs=[])
    fake_gh.prs[0]["headRefOid"] = "abc123abc123"
    fake_gh.prs[0]["updatedAt"] = stale_updated_at
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result1 = app.review(456)
    assert result1.ok is False
    state = load_state(app.paths.state_file)
    events = _events(state, "ci_run_never_created")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["pr_number"] == 456
    assert payload["issue_number"] == 123
    assert payload["head_sha"] == "abc123abc123"
    assert payload["branch"] == "agent/issue-123-fix-search"
    assert set(payload["missing_checks"]) == {"Tests passed", "Lint & Format", "Pre-commit"}

    result2 = app.review(456)
    assert result2.ok is False
    state = load_state(app.paths.state_file)
    assert len(_events(state, "ci_run_never_created")) == 1

    fake_gh.prs[0]["headRefOid"] = "def456def456"
    fake_gh.prs[0]["updatedAt"] = stale_updated_at
    result3 = app.review(456)
    assert result3.ok is False
    state = load_state(app.paths.state_file)
    assert len(_events(state, "ci_run_never_created")) == 2

    control_tmp = tmp_path / "control"
    control_paths = runtime_paths(control_tmp, config.runtime.state_dir)
    control_gh = FakeGitHubWithMissingRequiredAndRuns(runs=[{"id": 1, "status": "queued"}])
    control_gh.prs[0]["headRefOid"] = "abc123abc123"
    control_gh.prs[0]["updatedAt"] = stale_updated_at
    control_app = OrchestratorApp(control_tmp, control_paths, config, control_gh)

    control_result = control_app.review(456)
    assert control_result.ok is False
    control_state = load_state(control_app.paths.state_file)
    assert len(_events(control_state, "ci_run_never_created")) == 0


def test_ci_run_never_created_stays_silent_when_the_runs_query_fails(tmp_path: Path) -> None:
    config = _required_checks_config(ci_run_never_created_grace_minutes=5)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    stale_updated_at = (
        (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    )

    fake_gh = FakeGitHubWithMissingRequiredAndRuns(runs=None)
    fake_gh.prs[0]["headRefOid"] = "abc123abc123"
    fake_gh.prs[0]["updatedAt"] = stale_updated_at
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)
    assert result.ok is False
    state = load_state(app.paths.state_file)
    assert len(_events(state, "ci_run_never_created")) == 0
    assert "ci_run_never_created_head" not in state["prs"]["456"]


def test_ci_run_never_created_fires_for_an_escalated_pr(tmp_path: Path) -> None:
    config = _required_checks_config(ci_run_never_created_grace_minutes=5)
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    stale_updated_at = (
        (datetime.now(UTC) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    )

    fake_gh = FakeGitHubWithMissingRequiredAndRuns(runs=[])
    fake_gh.prs[0]["headRefOid"] = "abc123abc123"
    fake_gh.prs[0]["updatedAt"] = stale_updated_at
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": [],
        }
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(paths.state_file, state)

    result = app.review(456)
    assert result.ok is True
    assert result.data.get("pass_skipped") is True

    state = load_state(app.paths.state_file)
    events = _events(state, "ci_run_never_created")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["pr_number"] == 456
    assert payload["issue_number"] == 123
    assert payload["head_sha"] == "abc123abc123"
    assert payload["escalated"] is True
    assert state["prs"]["456"]["ci_run_never_created_head"] == "abc123abc123"

    result2 = app.review(456)
    assert result2.data.get("pass_skipped") is True
    state = load_state(app.paths.state_file)
    assert len(_events(state, "ci_run_never_created")) == 1


def test_blocked_chain_dead_alerts_once_per_transition(tmp_path: Path) -> None:
    app = _blocked_app(tmp_path)

    def _mark_blocker_escalated() -> None:
        with state_lock(app.paths.state_file):
            state = load_state(app.paths.state_file)
            state["issues"]["743"] = {"number": 743, "status": "escalated"}
            save_state(app.paths.state_file, state)

    def _clear_blocker_escalation() -> None:
        with state_lock(app.paths.state_file):
            state = load_state(app.paths.state_file)
            state["issues"]["743"] = {"number": 743, "status": "in_progress"}
            save_state(app.paths.state_file, state)

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 0

    _mark_blocker_escalated()
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    chain_events = _events(state, "dispatch_blocked_chain_dead")
    assert len(chain_events) == 1
    assert chain_events[0]["payload"] == {"issue": 752, "chain_root": [743]}

    app.dispatch(limit=10)
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 1

    _clear_blocker_escalation()
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 1
    assert state["issues"]["752"].get("chain_dead_alerted_blockers") is None

    _mark_blocker_escalated()
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 2


def _blocked_app_with_blocker_pr(tmp_path: Path) -> OrchestratorApp:
    app = _blocked_app(tmp_path)
    app.gh.prs.append(
        {
            "number": 1627,
            "title": "fix: foundation work for #743",
            "url": "https://example.test/pull/1627",
            "headRefName": "agent/issue-743-foundation",
            "baseRefName": "main",
            "headRefOid": "sha-743-head",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #743\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    )
    return app


def _seed_blocker_pr_state(
    app: OrchestratorApp,
    *,
    status: str,
    is_missing_checks_only_block: bool = False,
    ci_run_never_created_head: str | None = None,
    janitor_failures: list[str] | None = None,
) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        pr_entry: dict[str, Any] = {
            "number": 1627,
            "issue_number": 743,
            "status": status,
            "janitor_ok": False,
        }
        if janitor_failures is not None:
            pr_entry["janitor_failures"] = janitor_failures
        if is_missing_checks_only_block:
            pr_entry["is_missing_checks_only_block"] = True
        if ci_run_never_created_head is not None:
            pr_entry["ci_run_never_created_head"] = ci_run_never_created_head
        state["prs"]["1627"] = pr_entry
        save_state(app.paths.state_file, state)


def test_blocked_chain_dead_no_alert_for_transient_missing_checks_only_pr(
    tmp_path: Path,
) -> None:
    app = _blocked_app_with_blocker_pr(tmp_path)
    _seed_blocker_pr_state(
        app,
        status="janitor_blocked",
        is_missing_checks_only_block=True,
        janitor_failures=["Required check(s) missing: Tests passed"],
    )

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 0
    assert state["issues"]["752"].get("chain_dead_alerted_blockers") is None


def test_blocked_chain_dead_alerts_when_missing_checks_pr_confirmed_ci_never_created(
    tmp_path: Path,
) -> None:
    app = _blocked_app_with_blocker_pr(tmp_path)
    _seed_blocker_pr_state(
        app,
        status="janitor_blocked",
        is_missing_checks_only_block=True,
        ci_run_never_created_head="sha-743-head",
        janitor_failures=["Required check(s) missing: Tests passed"],
    )

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    chain_events = _events(state, "dispatch_blocked_chain_dead")
    assert len(chain_events) == 1
    assert chain_events[0]["payload"] == {"issue": 752, "chain_root": [743]}


def test_blocked_chain_dead_alerts_for_durable_janitor_blocked_pr(
    tmp_path: Path,
) -> None:
    app = _blocked_app_with_blocker_pr(tmp_path)
    _seed_blocker_pr_state(
        app,
        status="janitor_blocked",
        is_missing_checks_only_block=False,
        janitor_failures=["PR has merge conflicts (mergeable=CONFLICTING)"],
    )

    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    chain_events = _events(state, "dispatch_blocked_chain_dead")
    assert len(chain_events) == 1
    assert chain_events[0]["payload"] == {"issue": 752, "chain_root": [743]}


def test_blocked_chain_dead_recovers_when_transient_pr_clears(
    tmp_path: Path,
) -> None:
    app = _blocked_app_with_blocker_pr(tmp_path)

    _seed_blocker_pr_state(
        app,
        status="janitor_blocked",
        is_missing_checks_only_block=True,
        janitor_failures=["Required check(s) missing: Tests passed"],
    )
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 0

    _seed_blocker_pr_state(
        app,
        status="reviewing",
        is_missing_checks_only_block=False,
        janitor_failures=[],
    )
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    assert len(_events(state, "dispatch_blocked_chain_dead")) == 0

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["743"] = {"number": 743, "status": "escalated"}
        save_state(app.paths.state_file, state)
    app.dispatch(limit=10)
    state = load_state(app.paths.state_file)
    chain_events = _events(state, "dispatch_blocked_chain_dead")
    assert len(chain_events) == 1
    assert chain_events[0]["payload"] == {"issue": 752, "chain_root": [743]}


def test_dispatch_skip_blocked_dedupes_with_cross_repo_blocker(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work import backlog_reachability
    from charlie_work.github_capabilities.cross_repo_blockers import CrossRepoBlocker

    foreign = CrossRepoBlocker(743, "Senkichi/fresh-eyes")
    monkeypatch.setattr(
        backlog_reachability, "get_github_issue_dependencies", lambda gh, number: [foreign]
    )
    app = _blocked_app(tmp_path, blocker_body="", open_blockers={foreign})

    for _ in range(3):
        app.dispatch(limit=10)

    state = load_state(app.paths.state_file)
    events = _events(state, "dispatch_skip_blocked")
    assert len(events) == 1
    assert events[0]["payload"]["blockers"] == ["senkichi/fresh-eyes#743"]
    assert state["issues"]["752"]["last_skip_blocked_blockers"] == ["senkichi/fresh-eyes#743"]
