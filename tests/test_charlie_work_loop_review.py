from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from _review_fixtures import (
    _approved_automerge,
    _fake_claude_worker_record,
    _make_loop_app,
    _required_checks_config,
    _write_review_packet,
)
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import AutoMergeConfig, OrchestratorConfig, ReviewDispatchConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_loop_dispatches_reviews_and_evaluates_merge(monkeypatch, tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True),
        auto_merge=AutoMergeConfig(
            enabled=True,
            strategy="squash",
            delete_branch=True,
            require_approved_review=True,
            required_checks=(),
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    (paths.root).mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    prs = [
        {
            "number": 456,
            "title": "Fix #456",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-456-fix",
            "baseRefName": "main",
            "headRefOid": "sha-456",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #456",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = prs
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(tmp_path, 456, "sha-456")

    def fake_launch(
        issue_number: int, branch: str, prompt_text: str, **kwargs: Any
    ) -> ClaudeWorkerRecord:
        pr_dir = app.paths.prs / f"pr-{issue_number}"
        decision = {
            "decision": "approved",
            "summary": "lgtm",
            "required_changes": [],
            "reviewed_head_sha": "sha-456",
            "reviewed_patch_id": "",
            "reviewed_at": "2026-07-06T12:00:00Z",
            "pr_number": issue_number,
            "issue_number": 456,
            "escalated": False,
        }
        (pr_dir / "review-decision.json").write_text(json.dumps(decision), encoding="utf-8")
        return _fake_claude_worker_record(issue_number, branch)

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", fake_launch)

    result = app.loop(merge=False)

    assert result.ok is True
    assert result.data["dispatch_reviews"]["launched_count"] == 1
    assert len(result.data["merges"]) == 1
    assert result.data["merges"][0]["can_merge"] is True


def test_loop_checks_unavailable_review_lands_in_errors_bucket(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithChecksUnavailable(FakeGitHub):
        def pr_checks(self, number: int):
            return None

    fake_gh = FakeGitHubWithChecksUnavailable()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.loop(merge=False)

    assert result.ok is False
    assert result.data["reviews"] == []
    assert result.data["merges"] == []
    assert len(result.data["errors"]) == 1
    assert result.data["errors"][0]["pr"] == 456
    assert "checks unavailable" in result.data["errors"][0]["error"].lower()


def test_loop_zero_checks_pr_does_not_land_in_errors_bucket(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubWithZeroChecks(FakeGitHub):
        def pr_checks(self, number: int):
            return []

    fake_gh = FakeGitHubWithZeroChecks()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.loop(merge=False)

    assert result.data["errors"] == []
    assert result.data["merges"] == []
    assert len(result.data["reviews"]) == 1
    assert result.data["reviews"][0]["pr"] == 456


def test_loop_isolates_per_pr_errors(tmp_path: Path) -> None:
    from charlie_work.github import GitHubError as _GitHubError

    class ExplodingGitHub(FakeGitHub):
        def pr_view(self, number: int):
            raise _GitHubError("merge conflict boom")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, ExplodingGitHub())

    result = app.loop(limit=0)

    assert result.data["errors"] == [{"pr": 456, "error": "merge conflict boom"}]
    assert result.ok is False


def test_loop_corrupt_review_decision_does_not_crash_or_merge(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        auto_merge=_approved_automerge(),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "review-decision.json").write_text("{truncated", encoding="utf-8")

    result = app.loop(limit=0)

    assert result.ok is True
    assert result.data["merges"] == []
    assert fake_gh.merged == []
    assert len(result.data["reviews"]) == 1


def test_loop_skips_review_for_approved_unmerged_pr(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubListingPRs(FakeGitHub):
        def run(self, args, *, json_output=False, allow_failure=False):
            if args[:2] == ["pr", "list"]:
                return list(self.prs) if json_output else ""
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubListingPRs()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "number": 456,
        "issue_number": 123,
        "decision": "approved",
        "status": "approved",
        "reviewed_head_sha": "sha-abc123",
    }
    save_state(paths.state_file, state)
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    result = app.loop(limit=0)

    assert result.data["reviews"] == []
    assert len(result.data["merges"]) == 1
    assert (123, "agent:reviewing") not in fake_gh.labels_added


def test_loop_pass_refreshes_pr_decision_cache_to_file_value(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubListingPRs(FakeGitHub):
        def run(self, args, *, json_output=False, allow_failure=False):
            if args[:2] == ["pr", "list"]:
                return list(self.prs) if json_output else ""
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubListingPRs()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "number": 456,
        "issue_number": 123,
        "status": "reviewing",
        "decision": "pending",
        "reviewed_head_sha": "stale-sha",
        "decision_path": "stale-path",
    }
    save_state(paths.state_file, state)

    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    decision_path = decision_dir / "review-decision.json"
    decision_path.write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    result = app.loop(limit=0)

    assert len(result.data["merges"]) == 1
    assert result.data["merges"][0]["merged"] is True

    refreshed = load_state(paths.state_file)["prs"]["456"]
    assert refreshed["decision"] == "approved"
    assert refreshed["reviewed_head_sha"] == "sha-abc123"
    assert refreshed["decision_path"] == str(decision_path)
    assert refreshed["issue_number"] == 123


def test_loop_re_reviews_when_head_moved_after_approval(tmp_path: Path) -> None:
    config = dataclasses.replace(
        _required_checks_config(), review_dispatch=ReviewDispatchConfig(enabled=True)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "number": 456,
        "issue_number": 123,
        "decision": "approved",
        "status": "approved",
        "reviewed_head_sha": "sha-abc123",
    }
    save_state(paths.state_file, state)
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )
    fake_gh.prs[0] = {**fake_gh.prs[0], "headRefOid": "sha-new-head"}
    fake_gh.pr_head_shas[456] = "sha-new-head"

    result = app.loop(limit=0)

    assert len(result.data["reviews"]) == 1
    assert result.data["merges"] == []
    assert (123, "agent:reviewing") in fake_gh.labels_added
    assert load_state(paths.state_file)["prs"]["456"]["status"] == "reviewing"


def test_loop_skips_review_and_merges_when_head_unchanged_after_approval(
    tmp_path: Path,
) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubListingPRs(FakeGitHub):
        def run(self, args, *, json_output=False, allow_failure=False):
            if args[:2] == ["pr", "list"]:
                return list(self.prs) if json_output else ""
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubListingPRs()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "number": 456,
        "issue_number": 123,
        "decision": "approved",
        "status": "approved",
        "reviewed_head_sha": "sha-abc123",
    }
    save_state(paths.state_file, state)
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    result = app.loop(limit=0)

    assert result.data["reviews"] == []
    assert len(result.data["merges"]) == 1
    assert result.data["merges"][0]["merged"] is True
    assert (123, "agent:reviewing") not in fake_gh.labels_added


def test_loop_no_merge_evaluates_readiness_but_skips_gh_merge(tmp_path: Path) -> None:
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    state = load_state(paths.state_file)
    state["prs"]["456"] = {
        "number": 456,
        "issue_number": 123,
        "decision": "approved",
        "status": "approved",
        "reviewed_head_sha": "sha-abc123",
    }
    save_state(paths.state_file, state)
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    result = app.loop(limit=0, merge=False)

    assert len(result.data["merges"]) == 1
    assert result.data["merges"][0]["merged"] is False
    assert fake_gh.merged == []


def test_loop_undecided_same_head_skips_review(tmp_path: Path) -> None:
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
        "headRefOid": "sha-same",
        "body": "Closes #123",
        "labels": [],
        "isCrossRepository": False,
    }
    app, fake_gh = _make_loop_app(tmp_path, prs=[pr])

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    import json as _json

    (pr_dir / "pr.json").write_text(
        _json.dumps({"number": 456, "headRefOid": "sha-same"}), encoding="utf-8"
    )

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert result.data["skipped_reviews"] == 1
    assert 456 not in review_calls


def test_loop_undecided_head_moved_invokes_review(tmp_path: Path) -> None:
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
        "headRefOid": "sha-new",
        "body": "Closes #123",
        "labels": [],
        "isCrossRepository": False,
    }
    app, fake_gh = _make_loop_app(tmp_path, prs=[pr])

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    import json as _json

    (pr_dir / "pr.json").write_text(
        _json.dumps({"number": 456, "headRefOid": "sha-old"}), encoding="utf-8"
    )

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert result.data["skipped_reviews"] == 0
    assert 456 in review_calls


def test_loop_undecided_same_head_skip_still_merges_on_approved_decision_file(
    tmp_path: Path,
) -> None:
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
        "headRefOid": "sha-abc123",
        "body": "Closes #123\n\nTests: regression coverage added.",
        "labels": [],
        "isCrossRepository": False,
    }
    config = _required_checks_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [pr]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    import json as _json

    (pr_dir / "pr.json").write_text(
        _json.dumps({"number": 456, "headRefOid": "sha-abc123"}), encoding="utf-8"
    )
    (pr_dir / "review-decision.json").write_text(
        _json.dumps({"decision": "approved", "reviewed_head_sha": "sha-abc123"}),
        encoding="utf-8",
    )

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert 456 not in review_calls
    assert result.data["skipped_reviews"] == 0
    assert len(result.data["merges"]) == 1
    assert result.data["merges"][0]["merged"] is True


def test_loop_undecided_no_packet_invokes_review(tmp_path: Path) -> None:
    pr = {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
        "headRefOid": "sha-abc",
        "body": "Closes #123",
        "labels": [],
        "isCrossRepository": False,
    }
    app, _ = _make_loop_app(tmp_path, prs=[pr])

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert result.data["skipped_reviews"] == 0
    assert 456 in review_calls
