from __future__ import annotations

from pathlib import Path
from _dispatch_fixtures import (
    _cross_repo_issue_body,
    _write_fleet_registry,
    _write_sibling_repo_file,
)
from _fakes_github import FakeGitHub
from charlie_work.config import (
    ClaudeCodeConfig,
    DevinConfig,
    DispatchConfig,
    LabelConfig,
    OrchestratorConfig,
    RuntimeConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_dry_run_skips_worker_launch(monkeypatch, tmp_path: Path) -> None:
    from charlie_work.adapters import AdapterSettings, SessionRequest, dispatch_sessions

    subprocess_calls: list[list[str]] = []

    def fake_subprocess(*args, **kwargs):
        subprocess_calls.append(args[0])
        raise AssertionError("subprocess should not be called in dry-run mode")

    monkeypatch.setattr("charlie_work.claude_code.subprocess.Popen", fake_subprocess)
    monkeypatch.setattr("charlie_work.devin_shell.subprocess.Popen", fake_subprocess)
    monkeypatch.setattr("charlie_work.subprocess_runner.subprocess.run", fake_subprocess)

    manifest_path = tmp_path / "manifest.json"
    results_path = tmp_path / "results.json"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("test prompt", encoding="utf-8")
    settings = AdapterSettings(adapter="claude-code", dry_run=True)
    request = SessionRequest(
        issue_number=1,
        issue_title="Test issue",
        prompt_path=prompt_path,
        branch_name="agent/issue-1-test",
    )

    results = dispatch_sessions(tmp_path, manifest_path, results_path, settings, [request])

    assert len(results) == 1
    assert results[0].ok is True
    assert results[0].error is None
    assert len(subprocess_calls) == 0


def test_dry_run_dispatch_leaves_state_unchanged(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        labels=LabelConfig(),
        dispatch=DispatchConfig(),
        devin=DevinConfig(),
        claude_code=ClaudeCodeConfig(),
        runtime=RuntimeConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    initial_state = {
        "issues": {},
        "prs": {},
        "events": [],
        "generated_at": "2024-01-01T00:00:00Z",
    }
    save_state(paths.state_file, initial_state)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(
        repo_root=tmp_path,
        paths=paths,
        config=config,
        gh=fake_gh,
        dry_run=True,
    )

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert result.data["selected_count"] == 1

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)

    assert final_state["issues"] == {}, "No issues should be marked as dispatched in state"
    assert final_state["prs"] == {}, "No PRs should be recorded"
    assert final_state["events"] == [], "No dispatch events should be recorded"


def test_dry_run_dispatch_dependency_gate_filter(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithDryRunDependencyGate(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 100,
                    "title": "Blocked issue (first in order)",
                    "url": "https://example.test/issues/100",
                    "body": "Blocked by #200",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
                {
                    "number": 101,
                    "title": "Eligible issue (second in order)",
                    "url": "https://example.test/issues/101",
                    "body": "No blockers",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
                {
                    "number": 200,
                    "title": "Blocker issue",
                    "url": "https://example.test/issues/200",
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
            return {200}

    fake_gh = FakeGitHubWithDryRunDependencyGate()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["attempted_count"] == 1

    assert len(result.data["sessions"]) == 1
    assert result.data["sessions"][0]["issue_number"] == 101

    dispatched_issue_numbers = {session["issue_number"] for session in result.data["sessions"]}
    assert 100 not in dispatched_issue_numbers

    assert "blocked" in result.data
    blocked_entries = {entry["issue"]: entry["blockers"] for entry in result.data["blocked"]}
    assert 100 in blocked_entries
    assert blocked_entries[100] == [200]


def test_dry_run_dispatch_does_not_write_worker_prompt(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        labels=LabelConfig(),
        dispatch=DispatchConfig(),
        devin=DevinConfig(),
        claude_code=ClaudeCodeConfig(),
        runtime=RuntimeConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    initial_state = {
        "issues": {},
        "prs": {},
        "events": [],
        "generated_at": "2024-01-01T00:00:00Z",
    }
    save_state(paths.state_file, initial_state)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(
        repo_root=tmp_path,
        paths=paths,
        config=config,
        gh=fake_gh,
        dry_run=True,
    )

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch()

    assert result.ok is True
    assert result.data["selected_count"] == 1

    issue_dir = paths.issues / "issue-123"
    assert not issue_dir.exists(), "dry-run dispatch must not create issue directories"
    assert not (issue_dir / "worker-prompt.md").exists(), (
        "dry-run dispatch must not write worker-prompt.md"
    )


def test_dry_run_dispatch_preserves_existing_worker_prompt(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        labels=LabelConfig(),
        dispatch=DispatchConfig(),
        devin=DevinConfig(),
        claude_code=ClaudeCodeConfig(),
        runtime=RuntimeConfig(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    branch_name = f"{config.dispatch.branch_prefix}-123-fix-search"
    initial_state = {
        "issues": {
            "123": {
                "number": 123,
                "status": "dispatched",
                "branch_name": branch_name,
            }
        },
        "prs": {},
        "events": [],
        "generated_at": "2024-01-01T00:00:00Z",
    }
    save_state(paths.state_file, initial_state)

    issue_dir = paths.issues / "issue-123"
    issue_dir.mkdir(parents=True, exist_ok=True)
    forensic_prompt = issue_dir / "worker-prompt.md"
    original_content = "# ORIGINAL CRASHED WORKER PROMPT\nDo not overwrite me."
    forensic_prompt.write_text(original_content, encoding="utf-8")

    fake_gh = FakeGitHub()
    app = OrchestratorApp(
        repo_root=tmp_path,
        paths=paths,
        config=config,
        gh=fake_gh,
        dry_run=True,
    )

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch()

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["sessions"][0]["recovery"] is not None

    assert forensic_prompt.read_text(encoding="utf-8") == original_content


def test_dry_run_intake_does_not_write_files_or_state(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    initial_state = {
        "issues": {},
        "prs": {},
        "events": [],
        "generated_at": "2024-01-01T00:00:00Z",
    }
    save_state(paths.state_file, initial_state)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    result = app.intake()

    assert result.ok is True
    assert "dry-run" in result.message.lower()
    assert len(result.data["issues"]) == 1
    assert result.data["issues"][0]["issue"] == 123

    issue_dir = paths.issues / "issue-123"
    assert not issue_dir.exists()
    assert not (issue_dir / "issue.json").exists()
    assert not (issue_dir / "worker-prompt.md").exists()

    assert fake_gh.labels_added == []

    with state_lock(paths.state_file):
        final_state = load_state(paths.state_file)
    assert final_state["issues"] == {}
    assert final_state["events"] == []


def test_dry_run_dispatch_cross_repo_gate_reports_without_mutating(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    fake_gh.issues[0]["body"] = _cross_repo_issue_body()
    sibling_root = tmp_path.parent / "sibling-ci-runners"
    _write_sibling_repo_file(sibling_root, "src/ci_fleet/suite_coverage.py")
    _write_fleet_registry(
        tmp_path / "fleet",
        {"owner/ci-runners": {"repo_root": str(sibling_root)}},
    )
    app = OrchestratorApp(
        repo_root=tmp_path,
        paths=paths,
        config=config,
        gh=fake_gh,
        dry_run=True,
    )

    result = app.dispatch()

    assert result.ok is True
    assert 123 in result.data["cross_repo_escalated_issue_numbers"]
    assert result.data["selected_count"] == 0
    session_issue_numbers = {session["issue_number"] for session in result.data["sessions"]}
    assert 123 not in session_issue_numbers

    assert (123, "agent:human-needed") not in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["issues"] == {}
    assert state["events"] == []


def test_dry_run_cross_repo_override_label_skips_both_gates(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    fake_gh.issues[0]["body"] = _cross_repo_issue_body()
    fake_gh.issues[0]["labels"].append({"name": config.labels.cross_repo_override})
    sibling_root = tmp_path.parent / "sibling-ci-runners"
    _write_sibling_repo_file(sibling_root, "src/ci_fleet/suite_coverage.py")
    _write_fleet_registry(
        tmp_path / "fleet",
        {"owner/ci-runners": {"repo_root": str(sibling_root)}},
    )
    app = OrchestratorApp(
        repo_root=tmp_path,
        paths=paths,
        config=config,
        gh=fake_gh,
        dry_run=True,
    )

    result = app.dispatch()

    assert result.ok is True
    assert result.data["cross_repo_escalated_issue_numbers"] == []
    assert result.data["cross_repo_override_issue_numbers"] == [123]
    assert result.data["selected_count"] == 1
    session_issue_numbers = {session["issue_number"] for session in result.data["sessions"]}
    assert 123 in session_issue_numbers

    state = load_state(paths.state_file)
    assert state["issues"] == {}
    assert state["events"] == []
