from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work.config import (
    NotifyConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub


def _write_review_packet(paths, pr_number: int, head_sha: str) -> None:
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        f'{{"number": {pr_number}, "headRefOid": "{head_sha}"}}', encoding="utf-8"
    )
    (pr_dir / "review-prompt.md").write_text("review prompt", encoding="utf-8")


def _seed_reviewing_issue(paths, pr_number: int, issue_number: int) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(issue_number)] = {
            "number": issue_number,
            "status": "reviewing",
        }
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
        }
        save_state(paths.state_file, state)


def test_dispatch_reviews_dry_run_does_not_escalate_at_attempt_cap(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _write_review_packet(paths, 456, "sha-abc123")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "reviewing"}
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "review_dispatch_attempt_count": 3,
            "review_dispatch_status": "review_dispatch_failed",
        }
        save_state(paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("status") != "escalated"
    assert state["issues"]["123"]["status"] == "reviewing"
    assert state["prs"]["456"]["review_dispatch_attempt_count"] == 3
    assert (123, config.labels.human_needed) not in fake_gh.labels_added


def test_dispatch_reviews_dry_run_does_not_write_quota_alert_marker(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
        notify=NotifyConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_reviewing_issue(paths, 456, 123)
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    throttled_until = (datetime.now(UTC) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["reviewer_quota"] = {
            "throttled_until": throttled_until,
            "probe_after": future,
        }
        save_state(paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data.get("deferred_reason") == "reviewer_quota_probe_backoff"
    state = load_state(paths.state_file)
    assert not (state.get("reviewer_quota") or {}).get("alerted_at")


def test_dispatch_reviews_dry_run_excludes_rescue_marked_pr(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _write_review_packet(paths, 456, "sha-abc123")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "reviewing"}
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "rescue_attempted": True,
            "rescue_cause": "request_changes",
        }
        save_state(paths.state_file, state)

    state_before = load_state(paths.state_file)
    result = app.dispatch_reviews()
    state_after = load_state(paths.state_file)

    assert result.ok is True
    assert 456 in result.data["rescue_marked_excluded"]
    assert 456 not in result.data.get("escalated_skipped", [])
    assert 456 not in result.data.get("merge_conflict_routed", [])
    assert result.data["selected_count"] == 0
    assert state_after == state_before


def test_dispatch_reviews_dry_run_reports_merge_conflict_routed(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["mergeable"] = "CONFLICTING"
    fake_gh.prs[0]["mergeStateStatus"] = "DIRTY"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_reviewing_issue(paths, 456, 123)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert 456 in result.data["merge_conflict_routed"]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "reviewing"
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added


def test_review_dry_run_does_not_write_packet_files(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)

    result = app.review(456)

    assert result.ok is True
    assert result.data.get("dry_run") is True
    pr_dir = paths.prs / "pr-456"
    assert not (pr_dir / "pr.json").exists()
    assert not (pr_dir / "checks.json").exists()
    assert not (pr_dir / "diff.patch").exists()
    assert not (pr_dir / "review-prompt.md").exists()
    assert not (pr_dir / "review-decision.json").exists()


def test_review_dry_run_does_not_reset_rework_counters(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "review_dispatch_attempt_count": 2,
            "no_op_rework_attempts": 1,
        }
        save_state(paths.state_file, state)

    result = app.review(456)

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["review_dispatch_attempt_count"] == 2
    assert state["prs"]["456"]["no_op_rework_attempts"] == 1
    assert state["prs"]["456"]["status"] == "janitor_blocked"


def test_review_dry_run_does_not_overwrite_terminal_verdict(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.pr_head_shas[456] = "sha-new-head"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    import json

    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "pr_number": 456,
                "issue_number": 123,
                "decision": "approved",
                "summary": "LGTM",
                "required_changes": [],
                "reviewed_head_sha": "sha-abc123",
                "reviewed_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    result = app.review(456)

    assert result.ok is True
    decision = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision["decision"] == "approved"
    assert decision["reviewed_head_sha"] == "sha-abc123"


def test_review_dry_run_does_not_mutate_state_at_all(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "reviewing",
            "review_dispatch_attempt_count": 3,
        }
        save_state(paths.state_file, state)

    state_before = load_state(paths.state_file)
    result = app.review(456)
    state_after = load_state(paths.state_file)

    assert result.ok is True
    assert state_after == state_before


def test_review_real_run_still_writes_packet(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=False)

    result = app.review(456)

    assert result.ok is True
    pr_dir = paths.prs / "pr-456"
    assert (pr_dir / "pr.json").exists()
    assert (pr_dir / "review-prompt.md").exists()
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "reviewing"
    assert state["prs"]["456"]["review_dispatch_attempt_count"] == 0
