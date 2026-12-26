from __future__ import annotations

import json
from pathlib import Path
import pytest
from _fakes_github import FakeGitHub
from charlie_work.config import (
    AutoMergeConfig,
    OrchestratorConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _merge_ready_fixtures import _stale_base_prs
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_merge_ready_stale_base_deferred(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
        {
            "number": 789,
            "title": "Fix #124: another",
            "url": "https://example.test/pull/789",
            "headRefName": "agent/issue-124-fix-another",
            "baseRefName": "main",
            "headRefOid": "sha-def456",
            "body": "Closes #124\n\nTests: added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]

    for pr_number, head_sha in [(456, "sha-abc123"), (789, "sha-def456")]:
        decision_dir = paths.prs / f"pr-{pr_number}"
        decision_dir.mkdir(parents=True, exist_ok=True)
        (decision_dir / "review-decision.json").write_text(
            json.dumps(
                {"decision": "approved", "reviewed_head_sha": head_sha},
                indent=2,
            ),
            encoding="utf-8",
        )

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    monkeypatch.setattr(fake_gh, "pr_update_branch", lambda pr_number: True)

    result_456 = app.merge_ready(456, merge=True)
    assert result_456.ok is True
    assert result_456.data["merged"] is True
    assert fake_gh.merged == [(456, "squash")]

    result_789 = app.merge_ready(789, merge=True, merge_train_head=789)
    assert result_789.ok is True
    assert result_789.data["can_merge"] is False
    assert result_789.data["merged"] is False
    assert result_789.data.get("stale_base") is True
    assert fake_gh.merged == [(456, "squash")]

    state = json.loads(paths.state_file.read_text())
    stale_events = [
        event for event in state["events"] if event["kind"] == "merge_deferred_stale_base"
    ]
    assert len(stale_events) == 1
    assert stale_events[0]["payload"]["pr_number"] == 789
    assert stale_events[0]["payload"]["reason"] == "base_stale"


def test_merge_ready_require_current_base_false_allows_stale_base(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="off",
            require_current_base=False,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "baseRefName": "main",
            "headRefOid": "sha-abc123",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
        {
            "number": 789,
            "title": "Fix #124: another",
            "url": "https://example.test/pull/789",
            "headRefName": "agent/issue-124-fix-another",
            "baseRefName": "main",
            "headRefOid": "sha-def456",
            "body": "Closes #124\n\nTests: added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]

    for pr_number, head_sha in [(456, "sha-abc123"), (789, "sha-def456")]:
        decision_dir = paths.prs / f"pr-{pr_number}"
        decision_dir.mkdir(parents=True, exist_ok=True)
        (decision_dir / "review-decision.json").write_text(
            json.dumps(
                {"decision": "approved", "reviewed_head_sha": head_sha},
                indent=2,
            ),
            encoding="utf-8",
        )

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result_456 = app.merge_ready(456, merge=True)
    assert result_456.data["merged"] is True

    result_789 = app.merge_ready(789, merge=True)
    assert result_789.data["can_merge"] is True
    assert result_789.data["merged"] is True
    assert result_789.data.get("stale_base") is not True
    assert fake_gh.merged == [(456, "squash"), (789, "squash")]

    state = json.loads(paths.state_file.read_text())
    assert not any(e["kind"] == "merge_deferred_stale_base" for e in state["events"])


def test_merge_ready_protection_strict_true_defers_even_when_config_disables_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs=True,
            require_current_base=False,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = _stale_base_prs()
    fake_gh.branch_protection_overrides["main"] = {"required_status_checks": {"strict": True}}

    for pr_number, head_sha in [(456, "sha-abc123"), (789, "sha-def456")]:
        decision_dir = paths.prs / f"pr-{pr_number}"
        decision_dir.mkdir(parents=True, exist_ok=True)
        (decision_dir / "review-decision.json").write_text(
            json.dumps({"decision": "approved", "reviewed_head_sha": head_sha}, indent=2),
            encoding="utf-8",
        )

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    monkeypatch.setattr(fake_gh, "pr_update_branch", lambda pr_number: True)

    result_456 = app.merge_ready(456, merge=True)
    assert result_456.data["merged"] is True

    result_789 = app.merge_ready(789, merge=True)
    assert result_789.data["can_merge"] is False
    assert result_789.data["merged"] is False
    assert result_789.data.get("stale_base") is True
    assert fake_gh.merged == [(456, "squash")]
    assert "main" in fake_gh.branch_protection_calls

    state = json.loads(paths.state_file.read_text())
    stale_events = [e for e in state["events"] if e["kind"] == "merge_deferred_stale_base"]
    assert len(stale_events) == 1
    assert stale_events[0]["payload"]["pr_number"] == 789


def test_merge_ready_protection_strict_false_still_syncs_stale_base_before_merge(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs=True,
        )
    )
    assert config.auto_merge.require_current_base is True
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = _stale_base_prs()
    fake_gh.branch_protection_overrides["main"] = {"required_status_checks": {"strict": False}}

    for pr_number, head_sha in [(456, "sha-abc123"), (789, "sha-def456")]:
        decision_dir = paths.prs / f"pr-{pr_number}"
        decision_dir.mkdir(parents=True, exist_ok=True)
        (decision_dir / "review-decision.json").write_text(
            json.dumps({"decision": "approved", "reviewed_head_sha": head_sha}, indent=2),
            encoding="utf-8",
        )

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result_456 = app.merge_ready(456, merge=True)
    assert result_456.data["merged"] is True
    assert fake_gh.pr_update_branch_calls == []

    result_789 = app.merge_ready(789, merge=True)
    assert fake_gh.pr_update_branch_calls == [789]
    assert result_789.data["merged"] is True
    assert fake_gh.merged == [(456, "squash"), (789, "squash")]


def test_merge_ready_strict_false_defers_when_sync_cannot_make_base_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs=True,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = _stale_base_prs()
    fake_gh.branch_protection_overrides["main"] = {"required_status_checks": {"strict": False}}

    for pr_number, head_sha in [(456, "sha-abc123"), (789, "sha-def456")]:
        decision_dir = paths.prs / f"pr-{pr_number}"
        decision_dir.mkdir(parents=True, exist_ok=True)
        (decision_dir / "review-decision.json").write_text(
            json.dumps({"decision": "approved", "reviewed_head_sha": head_sha}, indent=2),
            encoding="utf-8",
        )

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app.merge_ready(456, merge=True).data["merged"] is True

    update_calls: list[int] = []

    def _sync_reports_success_without_moving_head(pr_number: int) -> bool:
        update_calls.append(pr_number)
        return True

    monkeypatch.setattr(fake_gh, "pr_update_branch", _sync_reports_success_without_moving_head)

    result_789 = app.merge_ready(789, merge=True)
    assert update_calls == [789]
    assert result_789.data["can_merge"] is False
    assert result_789.data["merged"] is False
    assert result_789.data.get("stale_base") is True
    assert fake_gh.merged == [(456, "squash")]

    state = json.loads(paths.state_file.read_text())
    stale_events = [e for e in state["events"] if e["kind"] == "merge_deferred_stale_base"]
    assert len(stale_events) == 1
    assert stale_events[0]["payload"]["pr_number"] == 789
    assert stale_events[0]["payload"]["reason"] == "base_stale"


def test_merge_ready_strategy_off_skips_freshness_check_despite_protection_strict_true(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="off",
            require_current_base=False,
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = _stale_base_prs()
    fake_gh.branch_protection_overrides["main"] = {"required_status_checks": {"strict": True}}

    for pr_number, head_sha in [(456, "sha-abc123"), (789, "sha-def456")]:
        decision_dir = paths.prs / f"pr-{pr_number}"
        decision_dir.mkdir(parents=True, exist_ok=True)
        (decision_dir / "review-decision.json").write_text(
            json.dumps({"decision": "approved", "reviewed_head_sha": head_sha}, indent=2),
            encoding="utf-8",
        )

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result_456 = app.merge_ready(456, merge=True)
    assert result_456.data["merged"] is True

    result_789 = app.merge_ready(789, merge=True)
    assert result_789.data["merged"] is True
    assert result_789.data.get("stale_base") is not True
    assert fake_gh.merged == [(456, "squash"), (789, "squash")]
    assert fake_gh.branch_protection_calls == []


def test_merge_ready_next_mode_syncs_head_before_merge(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["mergeStateStatus"] = "BEHIND"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    assert result.data["merged"] is True
    assert fake_gh.merged == [(456, "squash")]
    assert fake_gh.prs[0]["headRefOid"] == "sha-abc123-updated"
    decision = json.loads((paths.prs / "pr-456" / "review-decision.json").read_text())
    assert decision["reviewed_head_sha"] == "sha-abc123-updated"


def test_merge_ready_next_mode_skips_non_head(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs = [
        {
            "number": 456,
            "title": "Fix #123: search",
            "url": "https://example.test/pull/456",
            "headRefName": "agent/issue-123-fix-search",
            "headRefOid": "sha-abc123",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #123\n\nTests: regression coverage added.",
            "labels": [],
            "isCrossRepository": False,
        },
        {
            "number": 789,
            "title": "Fix #124: another",
            "url": "https://example.test/pull/789",
            "headRefName": "agent/issue-124-fix-another",
            "headRefOid": "sha-def456",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #124\n\nTests: added.",
            "labels": [],
            "isCrossRepository": False,
        },
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    app.record_review(789, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    for idx, pr_number in enumerate((456, 789)):
        decision_path = paths.prs / f"pr-{pr_number}" / "review-decision.json"
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
        decision["reviewed_at"] = f"2026-07-12T00:00:0{idx}Z"
        decision_path.write_text(json.dumps(decision), encoding="utf-8")

    result = app.merge_ready(789, merge=True)

    assert result.ok is True
    assert result.data["merged"] is False
    assert result.data["can_merge"] is False
    assert "not the head" in result.message
    assert fake_gh.merged == []


def test_merge_ready_clean_stale_base_syncs_and_merges(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.compare_overrides[("main", "sha-abc123")] = {
        "base_commit": {"sha": "base-sha"},
        "merge_base_commit": {"sha": "base-sha-old"},
    }
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    assert result.data["merged"] is True
    assert fake_gh.merged == [(456, "squash")]
    assert fake_gh.prs[0]["headRefOid"] == "sha-abc123-updated"
    decision = json.loads((paths.prs / "pr-456" / "review-decision.json").read_text())
    assert decision["reviewed_head_sha"] == "sha-abc123-updated"


def test_merge_ready_current_base_no_sync(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests passed", "Lint & Format", "Pre-commit"),
            update_open_prs="next",
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.record_review(456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review")
    result = app.merge_ready(456, merge=True)

    assert result.ok is True
    assert result.data["merged"] is True
    assert fake_gh.merged == [(456, "squash")]
    assert fake_gh.prs[0]["headRefOid"] == "sha-abc123"
    decision = json.loads((paths.prs / "pr-456" / "review-decision.json").read_text())
    assert decision["reviewed_head_sha"] == "sha-abc123"
