from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
from _fakes_github import _IssueViewCountingGitHub


def test_janitor_block_writes_no_review_packet(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "isDraft": True, "body": ""}
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert fake_gh.pr_ready_calls == []
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    assert not packet.exists()
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"


def test_janitor_draft_only_block_auto_readies_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "isDraft": True}
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data["draft_readied"] is True
    assert fake_gh.pr_ready_calls == [456]
    assert fake_gh.pr_view(456)["isDraft"] is False
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    assert not packet.exists()
    recorded = query_events(paths.state_file, kind="draft_pr_ready_triggered")
    assert len(recorded) == 1
    assert recorded[0]["payload"]["pr_number"] == 456
    assert query_events(paths.state_file, kind="draft_pr_ready_held") == []


def test_janitor_draft_only_block_gh_pr_ready_failure_stays_blocked(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "isDraft": True}
    fake_gh.pr_ready_ok = False
    fake_gh.pr_ready_error = "gh: insufficient permissions to mark PR ready"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert result.data.get("draft_readied") is not True
    assert fake_gh.pr_ready_calls == [456]
    assert fake_gh.pr_view(456)["isDraft"] is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["prs"]["456"]["janitor_ok"] is False
    assert any("draft" in f.lower() for f in state["prs"]["456"]["janitor_failures"])
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    assert not packet.exists()
    recorded = query_events(paths.state_file, kind="draft_pr_ready_failed")
    assert len(recorded) == 1
    assert recorded[0]["level"] == "warning"
    assert recorded[0]["payload"]["pr_number"] == 456
    assert "insufficient permissions" in recorded[0]["payload"]["error"]

    app.review(456)
    assert fake_gh.pr_ready_calls == [456, 456]
    recorded_again = query_events(paths.state_file, kind="draft_pr_ready_failed")
    assert len(recorded_again) == 1


def test_janitor_draft_only_block_merge_hold_on_pr_suppresses_auto_ready(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _IssueViewCountingGitHub()
    fake_gh.prs[0] = {
        **fake_gh.prs[0],
        "isDraft": True,
        "labels": [{"name": config.labels.merge_hold}],
    }
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert fake_gh.pr_ready_calls == []
    assert fake_gh.issue_view_calls == [123]
    assert fake_gh.pr_view(456)["isDraft"] is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["prs"]["456"]["draft_ready_held_reason"] == "operator_merge_hold"
    recorded = query_events(paths.state_file, kind="draft_pr_ready_held")
    assert len(recorded) == 1
    assert recorded[0]["payload"]["pr_number"] == 456
    assert recorded[0]["payload"]["reason"] == "operator_merge_hold"
    assert recorded[0]["level"] == "warning"


def test_janitor_draft_only_block_merge_hold_on_issue_suppresses_auto_ready(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "isDraft": True}
    fake_gh.issues[0]["labels"] = [
        {"name": config.labels.ready},
        {"name": config.labels.merge_hold},
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert fake_gh.pr_ready_calls == []
    assert fake_gh.pr_view(456)["isDraft"] is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["prs"]["456"]["draft_ready_held_reason"] == "operator_merge_hold"
    recorded = query_events(paths.state_file, kind="draft_pr_ready_held")
    assert len(recorded) == 1
    assert recorded[0]["payload"]["reason"] == "operator_merge_hold"


@pytest.mark.parametrize("degraded_payload", [{}, {"number": 123}])
def test_janitor_draft_only_block_merge_hold_check_unavailable_fails_safe(
    tmp_path: Path, degraded_payload: dict[str, Any]
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class DegradedIssueViewGitHub(FakeGitHub):
        def issue_view(self, number: int):
            if number == 123:
                return degraded_payload
            return super().issue_view(number)

    fake_gh = DegradedIssueViewGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "isDraft": True}
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert fake_gh.pr_ready_calls == []
    assert fake_gh.pr_view(456)["isDraft"] is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "janitor_blocked"
    assert state["prs"]["456"]["draft_ready_held_reason"] == "merge_hold_check_unavailable"
    recorded = query_events(paths.state_file, kind="draft_pr_ready_held")
    assert len(recorded) == 1
    assert recorded[0]["payload"]["reason"] == "merge_hold_check_unavailable"


def test_janitor_draft_only_block_issue_view_raise_never_calls_pr_ready(
    tmp_path: Path,
) -> None:
    from charlie_work.github import GitHubError as _GitHubError

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class RaisingIssueViewGitHub(FakeGitHub):
        def issue_view(self, number: int):
            if number == 123:
                raise _GitHubError("transient gh issue view failure")
            return super().issue_view(number)

    fake_gh = RaisingIssueViewGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "isDraft": True}
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    with pytest.raises(_GitHubError):
        app.review(456)

    assert fake_gh.pr_ready_calls == []
    assert fake_gh.pr_view(456)["isDraft"] is True
    state = load_state(paths.state_file)
    assert "456" not in state.get("prs", {})


def test_janitor_draft_only_block_merge_hold_event_dedupes_and_refires_after_lift(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    hold_label = config.labels.merge_hold
    fake_gh.prs[0] = {
        **fake_gh.prs[0],
        "isDraft": True,
        "labels": [{"name": hold_label}],
    }
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    first = app.review(456)
    assert first.ok is False
    assert fake_gh.pr_ready_calls == []
    assert len(query_events(paths.state_file, kind="draft_pr_ready_held")) == 1

    second = app.review(456)
    assert second.ok is False
    assert fake_gh.pr_ready_calls == []
    assert len(query_events(paths.state_file, kind="draft_pr_ready_held")) == 1

    fake_gh.prs[0]["labels"] = []
    lifted = app.review(456)
    assert lifted.data.get("draft_readied") is True
    assert fake_gh.pr_ready_calls == [456]
    assert fake_gh.pr_view(456)["isDraft"] is False
    assert len(query_events(paths.state_file, kind="draft_pr_ready_held")) == 1

    fake_gh.prs[0]["isDraft"] = True
    fake_gh.prs[0]["labels"] = [{"name": hold_label}]
    reparked = app.review(456)
    assert reparked.ok is False
    assert fake_gh.pr_ready_calls == [456]
    held_events = query_events(paths.state_file, kind="draft_pr_ready_held")
    assert len(held_events) == 2
    assert all(e["payload"]["pr_number"] == 456 for e in held_events)

    fake_gh.prs[0]["isDraft"] = False
    fake_gh.prs[0]["labels"] = []
    bypassed = app.review(456)
    assert bypassed.ok is True
    state_after_bypass = load_state(paths.state_file)
    assert state_after_bypass["prs"]["456"]["draft_ready_held_reason"] is None

    fake_gh.prs[0]["isDraft"] = True
    fake_gh.prs[0]["labels"] = [{"name": hold_label}]
    reparked_again = app.review(456)
    assert reparked_again.ok is False
    assert fake_gh.pr_ready_calls == [456]
    held_events_final = query_events(paths.state_file, kind="draft_pr_ready_held")
    assert len(held_events_final) == 3
    assert all(e["payload"]["pr_number"] == 456 for e in held_events_final)


def test_janitor_warnings_surface_in_review_packet(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0] = {**fake_gh.prs[0], "additions": 2000, "deletions": 10}
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    assert "Janitor warnings" in packet.read_text(encoding="utf-8")
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["janitor_ok"] is True
    assert state["prs"]["456"]["janitor_warnings"]
