from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
import pytest
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import (
    _TwoReworkIssuesGitHub,
    _api_worker_config_for_test,
    _fake_dispatch_sessions_writing_manifests,
    _seed_two_rework_issues,
)
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    WorkerRoleConfig,
)
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
    state_lock,
)
from charlie_work.workflow import OrchestratorApp


def test_dispatch_rework_regenerates_stale_brief_after_decision_edit(
    tmp_path: Path,
) -> None:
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

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": "agent:needs-rework"}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    app = OrchestratorApp(tmp_path, paths, config, ReworkGitHub())

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    brief_path = pr_dir / "rework-prompt.md"
    brief_path.write_text("# Rework\n\nThe previous cycle was a no-op.\n", encoding="utf-8")
    decision_path = pr_dir / "review-decision.json"
    decision_path.write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "corrected verdict",
                "required_changes": ["handle the empty-list case", "guard the index access"],
            }
        ),
        encoding="utf-8",
    )
    now = time.time()
    os.utime(brief_path, (now, now))
    os.utime(decision_path, (now + 10, now + 10))

    result = app.dispatch_rework()

    assert result.ok is True, result.message
    assert result.data["selected_count"] == 1
    regenerated = brief_path.read_text(encoding="utf-8")
    assert "handle the empty-list case" in regenerated
    assert "guard the index access" in regenerated
    assert "The previous cycle was a no-op." not in regenerated


def test_dispatch_rework_regenerates_brief_after_renderer_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work import rework_prompts as rework_prompts_module
    from charlie_work.workflow import _is_verdict_newer_than_brief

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

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": "agent:needs-rework"}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    decision_path.write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "needs work",
                "required_changes": ["handle the empty-list case"],
            }
        ),
        encoding="utf-8",
    )
    pr = gh.prs[0]
    brief_path = app._write_rework_prompt(pr, 123, "the operational note")
    original = brief_path.read_text(encoding="utf-8")
    assert "handle the empty-list case" in original

    now = time.time()
    os.utime(decision_path, (now, now))
    os.utime(brief_path, (now + 10, now + 10))
    assert not _is_verdict_newer_than_brief(decision_path, brief_path)

    monkeypatch.setattr(
        rework_prompts_module,
        "_render_required_changes_section",
        lambda decision: "## Required changes\n\nRENDERED-BY-NEW-CODE\n",
    )

    result = app.dispatch_rework()

    assert result.ok is True, result.message
    assert result.data["selected_count"] == 1
    regenerated = brief_path.read_text(encoding="utf-8")
    assert "RENDERED-BY-NEW-CODE" in regenerated
    assert "the operational note" in regenerated
    events = query_events(paths.state_file, kind="rework_brief_regenerated")
    assert len(events) == 1, events
    assert events[0]["payload"]["reason"] == "renderer_drift"
    assert events[0]["payload"]["pr_number"] == 456


def test_dispatch_rework_leaves_brief_untouched_when_nothing_changed(
    tmp_path: Path,
) -> None:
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

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": "agent:needs-rework"}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "needs work",
                "required_changes": ["handle the empty-list case"],
            }
        ),
        encoding="utf-8",
    )
    pr = gh.prs[0]
    brief_path = app._write_rework_prompt(pr, 123, "the operational note")
    before = brief_path.read_text(encoding="utf-8")
    before_mtime = brief_path.stat().st_mtime_ns

    result = app.dispatch_rework()

    assert result.ok is True, result.message
    assert brief_path.read_text(encoding="utf-8") == before
    assert brief_path.stat().st_mtime_ns == before_mtime


def test_dispatch_rework_does_not_regenerate_when_sidecar_is_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from charlie_work import rework_prompts as rework_prompts_module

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

    class ReworkGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": "agent:needs-rework"}]

    paths.root.mkdir(parents=True, exist_ok=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)

    gh = ReworkGitHub()
    app = OrchestratorApp(tmp_path, paths, config, gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    decision_path.write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "needs work",
                "required_changes": ["handle the empty-list case"],
            }
        ),
        encoding="utf-8",
    )
    pr = gh.prs[0]
    brief_path = app._write_rework_prompt(pr, 123, "the operational note")
    (pr_dir / "rework-dispatch-note.txt").write_bytes(b"\xff\xfe not utf-8 \xff")
    before = brief_path.read_text(encoding="utf-8")

    now = time.time()
    os.utime(decision_path, (now, now))
    os.utime(brief_path, (now + 10, now + 10))

    monkeypatch.setattr(
        rework_prompts_module,
        "_render_required_changes_section",
        lambda decision: "## Required changes\n\nRENDERED-BY-NEW-CODE\n",
    )

    result = app.dispatch_rework()

    assert result.ok is True, result.message
    assert brief_path.read_text(encoding="utf-8") == before
    assert "the operational note" in before


def test_dispatch_rework_combined_manifest_mixed_label(tmp_path: Path, fake_host) -> None:
    from charlie_work.config import RescueConfig

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
        rescue=RescueConfig(enabled=True, worker_model="claude-opus-4-1"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_two_rework_issues(paths, config, rescue_issue_numbers={124})
    fake_gh = _TwoReworkIssuesGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    manifest_writes: list[str] = []
    fake_host(
        worker_launch=FakeWorkerLauncher(
            [_fake_dispatch_sessions_writing_manifests(manifest_writes, tmp_path)]
        )
    )

    result = app.dispatch_rework(limit=5)

    assert result.ok is True
    manifest_path = tmp_path / ".var" / "charlie-work" / "dispatches" / "session-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    session_issue_numbers = {s["issue_number"] for s in manifest["sessions"]}
    assert session_issue_numbers == {123, 124}
    assert manifest["adapter"] == "mixed"
    assert "more than one worker" in " ".join(manifest["instructions"])


def test_dispatch_rework_combined_manifest_homogeneous_label(tmp_path: Path, fake_host) -> None:
    from charlie_work.config import RescueConfig

    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="claude-code"),
        api_worker=_api_worker_config_for_test(enabled=True),
        rescue=RescueConfig(enabled=True, worker_model="claude-opus-4-1"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_two_rework_issues(paths, config, rescue_issue_numbers={124})
    fake_gh = _TwoReworkIssuesGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    manifest_writes: list[str] = []
    fake_host(
        worker_launch=FakeWorkerLauncher(
            [_fake_dispatch_sessions_writing_manifests(manifest_writes, tmp_path)]
        )
    )

    result = app.dispatch_rework(limit=5)

    assert result.ok is True
    manifest_path = tmp_path / ".var" / "charlie-work" / "dispatches" / "session-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    session_issue_numbers = {s["issue_number"] for s in manifest["sessions"]}
    assert session_issue_numbers == {123, 124}
    assert manifest["adapter"] == "claude-code"
    assert "multiple worker adapters" not in " ".join(manifest["instructions"])


def test_dispatch_rework_no_rescue_skips_redundant_manifest_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_host
) -> None:
    config = OrchestratorConfig(
        devin=DevinConfig(),
        worker=WorkerRoleConfig(harness="devin-shell"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_two_rework_issues(paths, config, rescue_issue_numbers=set())
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        del state["issues"]["124"]
        save_state(paths.state_file, state)
    fake_gh = _TwoReworkIssuesGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    from charlie_work.adapters import write_session_manifest as _real_wsm

    manifest_write_count = 0

    def _counting_write_session_manifest(path, requests, *, adapter="manual"):
        nonlocal manifest_write_count
        manifest_write_count += 1
        return _real_wsm(path, requests, adapter=adapter)

    monkeypatch.setattr(
        "charlie_work.workflow.write_session_manifest",
        _counting_write_session_manifest,
    )
    monkeypatch.setattr(
        "charlie_work.adapters.write_session_manifest",
        _counting_write_session_manifest,
    )

    def _fake_dispatch_sessions(_repo_root, manifest_path, results_path, settings, requests):
        from charlie_work.adapters import SessionDispatchResult, write_session_results

        _counting_write_session_manifest(manifest_path, requests, adapter=settings.adapter)
        results = [
            SessionDispatchResult(
                issue_number=r.issue_number,
                issue_title=r.issue_title,
                prompt_path=str(r.prompt_path),
                branch_name=r.branch_name,
                adapter=settings.adapter,
                ok=True,
                pid=4242,
                process_start_time=1.0,
            )
            for r in requests
        ]
        write_session_results(results_path, results)
        return results

    fake_host(worker_launch=FakeWorkerLauncher([_fake_dispatch_sessions]))

    result = app.dispatch_rework(limit=5)

    assert result.ok is True
    assert manifest_write_count == 1
    manifest_path = tmp_path / ".var" / "charlie-work" / "dispatches" / "session-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["adapter"] == "devin-shell"
