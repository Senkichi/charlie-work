from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub, FakeGitHubWithChecks
from _helpers import _STALE_CI_REQUIRED
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import (
    AutoMergeConfig,
    OrchestratorConfig,
    ReviewConfig,
    ReviewDispatchConfig,
    TestAdequacyConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _dispatch_reviews_app(
    tmp_path: Path,
    *,
    prs: list[dict[str, Any]] | None = None,
    enabled: bool = True,
    dry_run: bool = False,
) -> OrchestratorApp:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=enabled),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    if prs is not None:
        fake_gh.prs = prs
    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run)


def _write_review_packet(
    tmp_path: Path,
    pr_number: int,
    packet_head_sha: str,
    decision: dict[str, Any] | None = None,
) -> Path:
    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        json.dumps({"number": pr_number, "headRefOid": packet_head_sha}),
        encoding="utf-8",
    )
    (pr_dir / "review-prompt.md").write_text(
        f"review prompt for PR #{pr_number}",
        encoding="utf-8",
    )
    if decision is not None:
        (pr_dir / "review-decision.json").write_text(
            json.dumps(decision),
            encoding="utf-8",
        )
    return pr_dir


def _make_dead_review_sidecar(
    reviews_dir: Path,
    pr_number: int,
    log_text: str,
    *,
    started_at: str | None = None,
) -> Path:
    reviews_dir.mkdir(parents=True, exist_ok=True)
    log_path = reviews_dir / f"issue-{pr_number}-review.claude.log"
    log_path.write_text(log_text, encoding="utf-8")
    sidecar = {
        "issue_number": pr_number,
        "branch": f"agent/issue-{pr_number}-fix",
        "worktree_path": str(reviews_dir / f"issue-{pr_number}"),
        "prompt_path": str(reviews_dir / f"issue-{pr_number}-review-prompt.md"),
        "command": ["claude", "-p", "--permission-mode", "plan"],
        "pid": 99999,
        "started_at": started_at or "2026-07-06T12:00:00Z",
        "log_path": str(log_path),
        "error": None,
        "process_start_time": 1.0,
    }
    sidecar_path = reviews_dir / f"issue-{pr_number}.claude.json"
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    return sidecar_path


def _make_dead_opencode_review_sidecar(
    reviews_dir: Path,
    pr_number: int,
    log_text: str,
    *,
    started_at: str | None = None,
) -> Path:
    reviews_dir.mkdir(parents=True, exist_ok=True)
    log_path = reviews_dir / f"issue-{pr_number}-review.claude.log"
    log_path.write_text(log_text, encoding="utf-8")
    sidecar = {
        "issue_number": pr_number,
        "branch": f"agent/issue-{pr_number}-fix",
        "worktree_path": str(reviews_dir / f"issue-{pr_number}"),
        "prompt_path": str(reviews_dir / f"issue-{pr_number}-review-prompt.md"),
        "command": ["opencode", "run", "--auto", "--format", "json"],
        "pid": 99999,
        "started_at": started_at or "2026-07-06T12:00:00Z",
        "log_path": str(log_path),
        "error": None,
        "process_start_time": 1.0,
        "adapter_kind": "opencode",
    }
    sidecar_path = reviews_dir / f"issue-{pr_number}.opencode.json"
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    return sidecar_path


def _set_review_dispatched_state(
    app: OrchestratorApp,
    pr_number: int,
    issue_number: int,
    dispatched_at: str,
) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": dispatched_at,
            "review_dispatch_pending_at": None,
            "review_dispatch_failed_at": None,
            "reviewer_pid": 99999,
            "reviewer_process_start_time": 1.0,
        }
        save_state(app.paths.state_file, state)


def _write_review_events(
    reviews_dir: Path, pr_number: int, *, turns: int, tool_calls: int = 0
) -> Path:
    reviews_dir.mkdir(parents=True, exist_ok=True)
    events_path = reviews_dir / f"issue-{pr_number}-review.events.jsonl"
    lines: list[str] = []
    for index in range(turns):
        content: list[dict[str, Any]] = [{"type": "text", "text": f"Analysis step {index + 1}."}]
        if index < tool_calls:
            content.append({"type": "tool_use", "id": f"t{index}", "name": "Read", "input": {}})
        lines.append(json.dumps({"type": "assistant", "message": {"content": content}}))
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return events_path


def _fake_claude_worker_record(pr_number: int, branch: str) -> ClaudeWorkerRecord:
    return ClaudeWorkerRecord(
        issue_number=pr_number,
        branch=branch,
        worktree_path="/fake/worktree",
        prompt_path="/fake/prompt.md",
        command=("claude", "-p"),
        pid=12345,
        started_at="2026-07-06T12:00:00Z",
        log_path="/fake/log.log",
        error=None,
        process_start_time=1.0,
    )


def _approved_automerge():
    from charlie_work.config import AutoMergeConfig

    return AutoMergeConfig(required_checks=(), require_approved_review=True)


def _make_loop_app(tmp_path: Path, *, prs: list[dict]) -> tuple[OrchestratorApp, FakeGitHub]:
    config = OrchestratorConfig(
        auto_merge=_approved_automerge(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    for pr in prs:
        pr.setdefault("state", "OPEN")
    fake_gh.prs = prs
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, fake_gh


def _required_checks_config(**kwargs) -> OrchestratorConfig:
    from charlie_work.config import AutoMergeConfig

    auto_merge = AutoMergeConfig(
        required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
        enabled=True,
        **kwargs,
    )
    return OrchestratorConfig(auto_merge=auto_merge)


_PR_NUMBER = 456


def _round_archive_app(tmp_path: Path) -> tuple[OrchestratorApp, Any]:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())
    return app, paths


def _record(app: OrchestratorApp, *, head: str, summary: str, required_changes: list[str]):
    app.gh.pr_head_shas[_PR_NUMBER] = head
    result = app.record_review(
        _PR_NUMBER,
        "request_changes",
        summary=summary,
        required_changes=required_changes,
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True, result.message
    return result


def _round_dir(paths: Any, round_number: int) -> Path:
    return paths.prs / f"pr-{_PR_NUMBER}" / "rounds" / f"round-{round_number}"


def _pr_dir(paths: Any) -> Path:
    return paths.prs / f"pr-{_PR_NUMBER}"


def _load_external_fixture(name: str) -> list[dict[str, Any]]:
    path = Path(__file__).parent / "fixtures" / "external_findings" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _review_queue_app(
    tmp_path: Path, *, prs: list[dict[str, Any]] | None = None, dry_run: bool = True
) -> OrchestratorApp:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    fake_gh = FakeGitHub()
    if prs is not None:
        fake_gh.prs = prs
    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run)


def _review_queue_carry_forward_app(
    tmp_path: Path,
    *,
    prs: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> OrchestratorApp:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    fake_gh = FakeGitHub()
    if prs is not None:
        fake_gh.prs = prs
    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run)


def _stale_ci_review_queue_app(
    tmp_path: Path,
    *,
    prs: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    dry_run: bool = False,
) -> OrchestratorApp:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(required_checks=_STALE_CI_REQUIRED))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    fake_gh = FakeGitHubWithChecks(checks=checks)
    fake_gh.prs = prs
    return OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=dry_run)


def _stale_ci_pr(pr_number: int, issue_number: int, head: str) -> dict[str, Any]:
    return {
        "number": pr_number,
        "title": f"Fix #{issue_number}",
        "url": f"https://example.test/pull/{pr_number}",
        "headRefName": f"agent/issue-{issue_number}-fix",
        "baseRefName": "main",
        "headRefOid": head,
        "mergeStateStatus": "CLEAN",
        "body": f"Closes #{issue_number}",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }


def _test_adequacy_app(
    tmp_path: Path,
    *,
    enabled: bool,
    max_rework_cycles: int = 2,
    min_product_lines: int = 10,
) -> OrchestratorApp:
    config = OrchestratorConfig(
        test_adequacy=TestAdequacyConfig(
            enabled=enabled,
            exempt_marker="Test-exempt:",
            min_product_lines=min_product_lines,
        ),
        review=ReviewConfig(max_rework_cycles=max_rework_cycles),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return OrchestratorApp(tmp_path, paths, config, FakeGitHub())
