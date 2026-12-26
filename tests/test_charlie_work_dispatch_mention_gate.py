from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp


def test_dispatch_merged_pr_mention_excludes_pr_merged_before_issue_created(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["createdAt"] = "2026-09-04T12:00:00Z"
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    fake_gh.prs[0]["mergedAt"] = "2026-08-13T00:00:00Z"

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == []
    assert result.data["merged_pr_referenced_issue_numbers"] == []
    assert result.data["merged_pr_closed_issue_numbers"] == []
    assert result.data["selected_count"] == 1
    assert (123, "agent:human-needed") not in fake_gh.labels_added
    assert 123 not in fake_gh.closed_issues
    state = load_state(paths.state_file)
    assert state["issues"].get("123", {}).get("merged_pr_mention_flagged_at") is None


def test_dispatch_merged_pr_mention_flags_pr_merged_after_issue_created(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["createdAt"] = "2026-09-04T12:00:00Z"
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    fake_gh.prs[0]["mergedAt"] = "2026-09-05T00:00:00Z"

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == [123]
    assert result.data["selected_count"] == 0
    assert (123, "agent:human-needed") in fake_gh.labels_added
    state = load_state(paths.state_file)
    flagged = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert len(flagged) == 1
    payload = flagged[0]["payload"]
    assert payload["issue_numbers"] == [123]
    assert payload["mentioning_prs"] == {
        "123": [
            {
                "number": 456,
                "merged_at": "2026-09-05T00:00:00Z",
                "merged_at_unknown": False,
            }
        ]
    }
    assert payload["merged_at_unknown"] == []


def test_dispatch_merged_pr_mention_missing_merged_at_flags_and_marks_unknown(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["createdAt"] = "2026-09-04T12:00:00Z"
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == [123]
    assert result.data["selected_count"] == 0
    assert (123, "agent:human-needed") in fake_gh.labels_added
    state = load_state(paths.state_file)
    flagged = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert len(flagged) == 1
    payload = flagged[0]["payload"]
    assert payload["issue_numbers"] == [123]
    assert payload["merged_at_unknown"] == [123]
    assert payload["mentioning_prs"] == {
        "123": [{"number": 456, "merged_at": None, "merged_at_unknown": True}]
    }


def test_dispatch_merged_pr_mention_ignores_private_issue_qualifier(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["createdAt"] = "2026-09-04T12:00:00Z"
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "docs: qualify bare issue refs"
    fake_gh.prs[0]["body"] = (
        "Rewrite bare references so the tracker is explicit: "
        "private issue #123 and private issues #124."
    )
    fake_gh.prs[0]["mergedAt"] = "2026-09-05T00:00:00Z"

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == []
    assert result.data["merged_pr_referenced_issue_numbers"] == []
    assert result.data["selected_count"] == 1
    assert (123, "agent:human-needed") not in fake_gh.labels_added


def test_finalize_strips_closed_ready_issue_when_mention_predates_issue_creation(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    now = datetime.now(timezone.utc)
    fake_gh.issues[0]["state"] = "CLOSED"
    fake_gh.issues[0]["createdAt"] = (now - timedelta(days=2)).isoformat()
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    fake_gh.prs[0]["mergedAt"] = (now - timedelta(days=30)).isoformat()

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert (123, config.labels.ready) in fake_gh.labels_removed
    assert result.data["merged_pr_flagged_issue_numbers"] == []
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "closed"
    stripped = [
        e
        for e in state.get("events", [])
        if e.get("kind") == "dispatch_closed_unmerged_ready_stripped"
    ]
    assert len(stripped) == 1
    assert stripped[0]["payload"]["issue_numbers"] == [123]


def test_finalize_temporally_valid_mention_still_protects_from_strip(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    now = datetime.now(timezone.utc)
    fake_gh.issues[0]["state"] = "CLOSED"
    fake_gh.issues[0]["createdAt"] = (now - timedelta(days=2)).isoformat()
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    fake_gh.prs[0]["mergedAt"] = (now - timedelta(hours=1)).isoformat()

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert (123, config.labels.ready) not in fake_gh.labels_removed
    assert result.data["merged_pr_flagged_issue_numbers"] == [123]
    assert (123, "agent:human-needed") in fake_gh.labels_added
    state = load_state(paths.state_file)
    stripped = [
        e
        for e in state.get("events", [])
        if e.get("kind") == "dispatch_closed_unmerged_ready_stripped"
    ]
    assert stripped == []


def test_dispatch_merged_pr_mention_slug_qualifier_foreign_vs_self(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["createdAt"] = "2026-09-04T12:00:00Z"
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = (
        "Cross-references: issue test-owner/test-repo#123 and issue other-owner/elsewhere#123."
    )
    fake_gh.prs[0]["mergedAt"] = "2026-09-05T00:00:00Z"

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == [123]
    assert result.data["selected_count"] == 0


def test_dispatch_merged_pr_mention_ignores_foreign_slug_qualifier(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.issues[0]["createdAt"] = "2026-09-04T12:00:00Z"
    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "See issue other-owner/elsewhere#123 for context."
    fake_gh.prs[0]["mergedAt"] = "2026-09-05T00:00:00Z"

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == []
    assert result.data["merged_pr_referenced_issue_numbers"] == []
    assert result.data["selected_count"] == 1
    assert (123, "agent:human-needed") not in fake_gh.labels_added
