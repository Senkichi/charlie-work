from __future__ import annotations

import json
import sys
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path

import pytest
from _src_ast import parsed, source_text

from _dispatch_fixtures import (
    _requests,
    _seed_backdated_dispatch_event,
)
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import FakeGitHub
from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work.config import (
    ConfigError,
    DevinConfig,
    DispatchConfig,
    NotifyConfig,
    OrchestratorConfig,
    WorkerRoleConfig,
    load_config,
)
from charlie_work.host.fakes import FakeProcessProbe, FakeWorkerLauncher
from charlie_work.instrumentation import log_event, query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)
from charlie_work.workflow import OrchestratorApp


def test_dispatch_sessions_staggers_between_launches(tmp_path: Path, monkeypatch) -> None:
    from charlie_work import adapters
    from charlie_work.adapters import AdapterSettings, dispatch_sessions
    from charlie_work.claude_code import ClaudeWorkerRecord

    sleep_calls: list[float] = []
    monkeypatch.setattr(adapters.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    def _fake_launch(issue_number, branch, prompt_text, **kwargs):
        return ClaudeWorkerRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(tmp_path / "wt"),
            prompt_path=str(tmp_path / "wt" / ".orchestrator-prompt.md"),
            command=("claude", "-p"),
            pid=1000 + issue_number,
            started_at="2026-07-10T00:00:00Z",
            log_path=str(tmp_path / "log"),
        )

    monkeypatch.setattr("charlie_work.claude_code.launch_claude_worker", _fake_launch)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    settings = AdapterSettings(adapter="claude-code", launch_stagger_seconds=45)

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        _requests(3, tmp_path),
    )

    assert len(results) == 3
    assert all(r.ok for r in results)
    assert sleep_calls == [45, 45]


def test_dispatch_sessions_single_launch_no_stagger_sleep(tmp_path: Path, monkeypatch) -> None:
    from charlie_work import adapters
    from charlie_work.adapters import AdapterSettings, dispatch_sessions
    from charlie_work.claude_code import ClaudeWorkerRecord

    sleep_calls: list[float] = []
    monkeypatch.setattr(adapters.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    def _fake_launch(issue_number, branch, prompt_text, **kwargs):
        return ClaudeWorkerRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(tmp_path / "wt"),
            prompt_path=str(tmp_path / "wt" / ".orchestrator-prompt.md"),
            command=("claude", "-p"),
            pid=1000 + issue_number,
            started_at="2026-07-10T00:00:00Z",
            log_path=str(tmp_path / "log"),
        )

    monkeypatch.setattr("charlie_work.claude_code.launch_claude_worker", _fake_launch)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    settings = AdapterSettings(adapter="claude-code", launch_stagger_seconds=45)

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        _requests(1, tmp_path),
    )

    assert len(results) == 1
    assert sleep_calls == []


def test_dispatch_sessions_zero_stagger_disables_sleep(tmp_path: Path, monkeypatch) -> None:
    from charlie_work import adapters
    from charlie_work.adapters import AdapterSettings, dispatch_sessions
    from charlie_work.claude_code import ClaudeWorkerRecord

    sleep_calls: list[float] = []
    monkeypatch.setattr(adapters.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    def _fake_launch(issue_number, branch, prompt_text, **kwargs):
        return ClaudeWorkerRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(tmp_path / "wt"),
            prompt_path=str(tmp_path / "wt" / ".orchestrator-prompt.md"),
            command=("claude", "-p"),
            pid=1000 + issue_number,
            started_at="2026-07-10T00:00:00Z",
            log_path=str(tmp_path / "log"),
        )

    monkeypatch.setattr("charlie_work.claude_code.launch_claude_worker", _fake_launch)

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    settings = AdapterSettings(adapter="claude-code", launch_stagger_seconds=0)

    results = dispatch_sessions(
        repo_root,
        tmp_path / "manifest.json",
        tmp_path / "results.json",
        settings,
        _requests(3, tmp_path),
    )

    assert len(results) == 3
    assert sleep_calls == []


def test_dispatch_launch_stagger_seconds_default_is_45() -> None:
    assert DispatchConfig().launch_stagger_seconds == 45


def test_dispatch_writes_worker_prompt_and_session_manifest(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    prompt_path = tmp_path / ".var" / "charlie-work" / "issues" / "issue-123" / "worker-prompt.md"
    manifest_path = tmp_path / ".var" / "charlie-work" / "dispatches" / "session-manifest.json"
    assert prompt_path.exists()
    assert manifest_path.exists()
    assert "Closes #123" in prompt_path.read_text(encoding="utf-8")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["sessions"][0]["branch_name"] == "agent/issue-123-fix-search"
    assert (123, "agent:queued") in fake_gh.labels_added
    assert (123, "agent:in-progress") not in fake_gh.labels_added


def test_dispatch_worker_template_selects_claude_code_variant(tmp_path: Path) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(worker_template="worker_claude_code.md"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    app.gh.prs[0]["state"] = "CLOSED"
    app.dispatch(limit=1)

    prompt_path = tmp_path / ".var" / "charlie-work" / "issues" / "issue-123" / "worker-prompt.md"
    text = prompt_path.read_text(encoding="utf-8")
    assert "git switch -c agent/issue-123-fix-search" in text
    assert "/create-branch" not in text


def test_dispatch_claim_site_has_no_redundant_ci_status_check() -> None:
    import ast

    workflow_path = Path(__file__).parents[1] / "src" / "charlie_work" / "workflow.py"
    dispatch_selection_path = (
        Path(__file__).parents[1] / "src" / "charlie_work" / "dispatch_selection.py"
    )
    apply_path = Path(__file__).parents[1] / "src" / "charlie_work" / "review_claim" / "apply.py"

    targets = {
        "dispatch_reviews",
        "_is_review_dispatchable",
        "_select_review_dispatch_candidates",
        "run_reviewer_dispatch",
    }
    forbidden = (
        "pr_checks",
        "summarize_checks",
        "failed_required_checks",
        "required_checks",
        "is_check_failure",
        "checkSuite",
        "statusCheckRollup",
    )

    found: dict[str, str] = {}
    for src_path in (workflow_path, dispatch_selection_path, apply_path):
        source = source_text(src_path)
        tree = parsed(src_path)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in targets:
                segment = ast.get_source_segment(source, node)
                assert segment is not None, f"could not extract source for {node.name}"
                found[node.name] = segment

    assert found.keys() == targets, (
        f"expected to find {sorted(targets)}, found {sorted(found)} -- "
        "a rename/move at the dispatch-claim site invalidated this probe's anchors"
    )

    violations = {
        name: [token for token in forbidden if token in segment] for name, segment in found.items()
    }
    violations = {name: tokens for name, tokens in violations.items() if tokens}
    assert not violations, (
        "a CI-status token was found at the dispatch-claim site -- this is the "
        "redundant-gate hazard: the janitor gate in review() must remain the "
        f"sole source of truth for 'is CI red': {violations}"
    )


def test_dispatch_with_recovery_passes_record_to_adapter(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.claude_code import ClaudeWorkerRecord

    captured: dict[str, object] = {}

    def _fake_launch(issue_number, branch, prompt_text, **kwargs):
        captured["recovery"] = kwargs.get("recovery")
        return ClaudeWorkerRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(tmp_path / "wt"),
            prompt_path=str(tmp_path / "wt" / ".orchestrator-prompt.md"),
            command=("claude", "-p"),
            pid=4242,
            started_at="2026-07-02T00:00:00Z",
            log_path=str(tmp_path / "log"),
        )

    monkeypatch.setattr("charlie_work.claude_code.launch_claude_worker", _fake_launch)
    config = OrchestratorConfig(worker=WorkerRoleConfig(harness="claude-code"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.pr_list = lambda: []

    seed = load_state(paths.state_file)
    seed["issues"]["123"] = {
        "number": 123,
        "status": "dispatched",
        "branch_name": "agent/issue-123-fix-search",
        "title": "Fix search",
        "url": "https://example.test/issues/123",
    }
    save_state(paths.state_file, seed)

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=1)

    assert result.ok is True
    assert captured["recovery"] is not None
    assert captured["recovery"]["status"] == "dispatched"
    assert captured["recovery"]["branch_name"] == "agent/issue-123-fix-search"
    assert (123, "agent:in-progress") in fake_gh.labels_added


def test_dispatch_config_max_open_agent_prs_validation_int(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text("dispatch:\n  max_open_agent_prs: true\n")
    with pytest.raises(
        ConfigError, match=r"^dispatch\.max_open_agent_prs: expected int, got True \(bool\)$"
    ):
        load_config(config_file)


def test_dispatch_config_max_open_agent_prs_validation_negative(tmp_path: Path) -> None:
    config_file = tmp_path / "orchestrator.config.yaml"
    config_file.write_text("dispatch:\n  max_open_agent_prs: -1\n")
    with pytest.raises(
        ConfigError, match=r"^dispatch\.max_open_agent_prs: expected >= 0, got -1$"
    ):
        load_config(config_file)


def test_dispatch_emits_attention_digest_for_live_worker_redispatch_averted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host,
) -> None:
    from charlie_work.adapters import SessionDispatchResult
    from charlie_work.state import empty_state, load_state, save_state

    digest_path = tmp_path / "digest.jsonl"
    config = OrchestratorConfig(
        dispatch=DispatchConfig(max_concurrent_sessions=1, default_limit=1),
        devin=DevinConfig(),
        notify=NotifyConfig(enabled=True, sink="file", file_path=str(digest_path)),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    state = empty_state()
    state["issues"]["123"] = {
        "number": 123,
        "status": "dispatched",
        "branch_name": "agent/issue-123-fix-search",
    }
    save_state(paths.state_file, state)

    fake_gh = FakeGitHub()
    fake_gh.prs = []
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="manual",
                ok=False,
                error="pid_alive",
                failure_kind="live_worker_redispatch_averted",
                pid=12345,
                process_start_time=1_234_567.0,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([fake_dispatch_sessions]))
    fake_host(probe=FakeProcessProbe({12345: 1_234_567.0}))

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["live_worker_count"] == 1

    digest_lines = digest_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(digest_lines) == 1
    digest = json.loads(digest_lines[0])
    transitions = digest["transitions"]
    assert len(transitions) == 1
    assert transitions[0]["issue_number"] == 123
    assert transitions[0]["health"] == "DISPATCH_AVERTED"
    assert transitions[0]["terminal_reason"] == "pid_alive"

    state = load_state(paths.state_file)
    assert state["issues"]["123"]["dispatch_alert"] == "DISPATCH_AVERTED"


def test_dispatch_pass_emits_dispatch_stale_event_when_backlog_is_stuck(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(dispatch_staleness_minutes=1))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.gh.prs[0]["state"] == "OPEN"
    old_ts = (
        (datetime.now(UTC) - timedelta(minutes=50))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    _seed_backdated_dispatch_event(paths.state_file, old_ts, [999])

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    stale_events = query_events(paths.state_file, kind="dispatch_stale")
    assert len(stale_events) == 1, stale_events
    assert stale_events[0]["level"] == "warning"
    payload = stale_events[0]["payload"]
    assert payload["stale"] is True
    assert payload["last_dispatch_at"] == old_ts


def test_dispatch_pass_does_not_emit_dispatch_stale_when_within_threshold(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(dispatch_staleness_minutes=240))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.gh.prs[0]["state"] == "OPEN"
    recent_ts = (
        (datetime.now(UTC) - timedelta(minutes=5))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    _seed_backdated_dispatch_event(paths.state_file, recent_ts, [999])

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    stale_events = query_events(paths.state_file, kind="dispatch_stale")
    assert stale_events == []


def test_dispatch_pass_persists_baseline_marker_on_successful_dispatch(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.gh.prs[0]["state"] = "CLOSED"

    before = datetime.now(UTC).replace(microsecond=0)
    result = app.dispatch(limit=1)
    after = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    state = load_state(paths.state_file)
    marker_ts = state["dispatch_cadence"]["last_non_empty_dispatch_at"]
    assert marker_ts is not None
    marker_time = datetime.fromisoformat(marker_ts.replace("Z", "+00:00"))
    assert before <= marker_time <= after
    assert state["dispatch_cadence"]["last_non_empty_dispatch_issue_numbers"] == [123]


def test_dispatch_pass_emits_dispatch_stale_only_once_within_reminder_window(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(dispatch_staleness_minutes=60))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.gh.prs[0]["state"] == "OPEN"
    old_ts = (
        (datetime.now(UTC) - timedelta(minutes=90))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    _seed_backdated_dispatch_event(paths.state_file, old_ts, [999])

    first = app.dispatch(limit=1)
    second = app.dispatch(limit=1)

    assert first.ok is True
    assert second.ok is True
    assert first.data["selected_count"] == 0
    assert second.data["selected_count"] == 0
    stale_events = query_events(paths.state_file, kind="dispatch_stale")
    assert len(stale_events) == 1, stale_events


def test_dispatch_stale_alert_clears_once_pass_actually_dispatches(tmp_path: Path) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(dispatch_staleness_minutes=60))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    old_ts = (
        (datetime.now(UTC) - timedelta(minutes=90))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    _seed_backdated_dispatch_event(paths.state_file, old_ts, [999])
    assert app.gh.prs[0]["state"] == "OPEN"

    first = app.dispatch(limit=1)
    assert first.data["selected_count"] == 0
    state = load_state(paths.state_file)
    assert state["dispatch_cadence"]["last_stale_alert_at"] is not None

    app.gh.prs[0]["state"] = "CLOSED"
    second = app.dispatch(limit=1)
    assert second.data["selected_count"] == 1

    state = load_state(paths.state_file)
    assert state["dispatch_cadence"]["last_stale_alert_at"] is None


def test_dispatch_pass_backfills_baseline_from_events_db_history(tmp_path: Path) -> None:
    import sqlite3

    config = OrchestratorConfig(dispatch=DispatchConfig(dispatch_staleness_minutes=60))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    assert app.gh.prs[0]["state"] == "OPEN"

    old_ts = (
        (datetime.now(UTC) - timedelta(minutes=90))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    log_event(paths.state_file, "dispatch", {"issue_numbers": [777]})
    conn = sqlite3.connect(paths.state_file.parent / "events.db")
    conn.execute("UPDATE events SET ts = ? WHERE kind = 'dispatch'", (old_ts,))
    conn.commit()
    conn.close()
    assert "dispatch_cadence" not in load_state(paths.state_file)

    result = app.dispatch(limit=1)

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["dispatch_cadence"]["baseline_backfill_attempted"] is True
    assert state["dispatch_cadence"]["last_non_empty_dispatch_at"] == old_ts
    stale_events = query_events(paths.state_file, kind="dispatch_stale")
    assert len(stale_events) == 1, stale_events


def test_empty_issue_numbers_dispatch_events_are_ignored(tmp_path: Path) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(dispatch_staleness_minutes=240))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.gh.prs[0]["state"] == "OPEN"
    old_ts = (
        (datetime.now(UTC) - timedelta(minutes=30))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    _seed_backdated_dispatch_event(paths.state_file, old_ts, [1])

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    state = load_state(paths.state_file)
    assert state["dispatch_cadence"]["last_non_empty_dispatch_at"] == old_ts
    assert state["dispatch_cadence"]["last_non_empty_dispatch_issue_numbers"] == [1]


def test_dispatch_isolates_label_write_failure(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.labels import TransitionOutcome
    from charlie_work.worktree import WorktreeInfo

    wt_path = tmp_path / "worktrees" / "agent-issue-123-fix-search"
    wt_path.mkdir(parents=True, exist_ok=True)

    def _fake_create_worktree(repo_root, branch, **kwargs):
        return WorktreeInfo(path=wt_path, branch=branch, venv_junction=None)

    monkeypatch.setattr(launch_checkout, "create_worktree", _fake_create_worktree)

    class LabelFailGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            return False

    config = OrchestratorConfig(
        devin=DevinConfig(shell_command=(sys.executable, "-c", "import sys; sys.exit(0)")),
        worker=WorkerRoleConfig(harness="devin-shell"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.gh.prs[0]["state"] = "CLOSED"
    result = app.dispatch(limit=1)

    assert 123 in result.data["label_errors"]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatched"
    label_error = state["issues"]["123"]["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "dispatched"
    assert label_error["outcome"] == TransitionOutcome.PARTIAL_FAILURE.value


def test_dispatch_label_error_reason_in_event_payload(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            )
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class LabelFailGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            return False

    fake_gh = LabelFailGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    app.gh.prs[0]["state"] = "CLOSED"

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert 123 in result.data["label_errors"]
    assert 123 in result.data["failures"]
    reason = result.data["failures"][123]
    assert "label transition" in reason
    assert "dispatched" in reason
    assert "partial_failure" in reason

    state = load_state(paths.state_file)
    dispatch_events = [e for e in state["events"] if e["kind"] == "dispatch"]
    assert dispatch_events
    payload = dispatch_events[-1]["payload"]
    assert "123" in payload["failures"]
    assert payload["failures"]["123"] == reason
