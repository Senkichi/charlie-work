from __future__ import annotations

from pathlib import Path


from charlie_work.config import (
    OrchestratorConfig,
    ReviewConfig,
    ReviewDispatchConfig,
)
from charlie_work.host.fakes import FakeProcessProbe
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


def _conflicting_gh() -> FakeGitHub:
    gh = FakeGitHub()
    gh.prs[0]["mergeable"] = "CONFLICTING"
    gh.prs[0]["mergeStateStatus"] = "DIRTY"
    return gh


def test_dispatch_reviews_routes_conflicting_pr_to_rework(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
        review=ReviewConfig(max_conflict_rework_attempts=3),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _conflicting_gh()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_reviewing_issue(paths, 456, 123)

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("review_dispatch_status") != "review_dispatch_pending"
    assert state["issues"]["123"]["status"] == "rework_requested"
    assert state["prs"]["456"]["status"] == "rework_requested"
    assert state["prs"]["456"]["conflict_rework_attempts"] == 1
    assert (123, config.labels.needs_rework) in fake_gh.labels_added
    assert len(result.data["merge_conflict_results"]) == 1
    assert result.data["merge_conflict_results"][0]["pr"] == 456
    assert result.data["merge_conflict_results"][0]["routed_to_rework"] is True


def test_dispatch_reviews_does_not_route_clean_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_reviewing_issue(paths, 456, 123)

    result = app.dispatch_reviews()

    state = load_state(paths.state_file)
    assert state["issues"]["123"].get("status") != "rework_requested"
    assert result.data["merge_conflict_results"] == []
    assert result.data["selected_count"] >= 1


def test_dispatch_reviews_conflict_skipped_when_reviewer_live(tmp_path: Path, fake_host) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _conflicting_gh()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    from datetime import UTC, datetime

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "reviewing"}
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "reviewer_pid": 424242,
            "reviewer_process_start_time": 1.0,
        }
        save_state(paths.state_file, state)
    fake_host(probe=FakeProcessProbe({424242: 1.0}))

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"].get("status") != "rework_requested"
    assert result.data["merge_conflict_results"] == []


def test_dispatch_reviews_conflict_skipped_when_escalated(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _conflicting_gh()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        state["prs"]["456"] = {"number": 456, "issue_number": 123, "status": "escalated"}
        save_state(paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert result.data["merge_conflict_results"] == []


def test_dispatch_reviews_conflict_dry_run_no_mutation(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _conflicting_gh()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_reviewing_issue(paths, 456, 123)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert 456 in result.data["merge_conflict_routed"]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "reviewing"
    assert (123, config.labels.needs_rework) not in fake_gh.labels_added
