from __future__ import annotations

import json
from pathlib import Path
from _fakes_github import FakeGitHub
from _incremental_review_fixtures import (
    BASE_NOISE_COMPARE_DIFF,
    ROUND1_HEAD,
    ROUND2_PR_DIFF,
    plant_round1,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.verdict_parsing import REVIEW_SESSION_SUMMARY_HEADING
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_review_first_round_has_no_prior_review_section(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (paths.prs / "pr-456" / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" not in packet
    assert not (paths.prs / "pr-456" / "interdiff.patch").exists()


def test_review_prior_verdict_pending_has_no_prior_review_section(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps({"decision": "pending", "reviewed_head_sha": "sha-old"}),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" not in packet


def test_review_round2_successful_compare_includes_prior_findings_and_interdiff(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "fix the null check in validate()",
                "required_changes": ["add null check", "handle empty list"],
                "reviewed_head_sha": "sha-old",
            }
        ),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "sha-old" in packet
    assert "fix the null check in validate()" in packet
    assert "add null check" in packet
    assert "handle empty list" in packet
    assert "still in scope" in packet

    interdiff_path = decision_dir / "interdiff.patch"
    assert interdiff_path.exists()
    interdiff_text = interdiff_path.read_text(encoding="utf-8")
    assert "sha-old" in interdiff_text
    assert "sha-abc123" in interdiff_text
    assert str(interdiff_path) in packet


def test_review_round2_failed_compare_omits_interdiff(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.compare_diff_overrides[("sha-old", "sha-abc123")] = None
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "fix the null check",
                "required_changes": ["add null check"],
                "reviewed_head_sha": "sha-old",
            }
        ),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "unavailable" in packet.lower()
    assert not (decision_dir / "interdiff.patch").exists()


def test_review_corrupted_decision_file_has_no_prior_review_section(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text("{not valid json", encoding="utf-8")
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" not in packet


def test_review_round3_surfaces_findings_from_every_prior_round(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    round1_decision = {
        "decision": "request_changes",
        "summary": "round-1 summary text",
        "required_changes": ["round-1 finding: add null check"],
        "reviewed_head_sha": "sha-r1",
    }
    round2_decision = {
        "decision": "request_changes",
        "summary": "round-2 summary text",
        "required_changes": ["round-2 finding: handle empty list"],
        "reviewed_head_sha": "sha-r2",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round2_dir = decision_dir / "rounds" / "round-2"
    round1_dir.mkdir(parents=True)
    round2_dir.mkdir(parents=True)
    (round1_dir / "review-decision.json").write_text(json.dumps(round1_decision), encoding="utf-8")
    (round2_dir / "review-decision.json").write_text(json.dumps(round2_decision), encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(
        json.dumps(round2_decision), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "### Round 1" in packet
    assert "### Round 2" in packet
    assert packet.index("### Round 1") < packet.index("### Round 2")
    assert "round-1 finding: add null check" in packet
    assert "round-2 finding: handle empty list" in packet
    assert "round-1 summary text" in packet
    assert "round-2 summary text" in packet

    interdiff_path = decision_dir / "interdiff.patch"
    assert interdiff_path.exists()
    interdiff_text = interdiff_path.read_text(encoding="utf-8")
    assert "sha-r2" in interdiff_text
    assert "sha-abc123" in interdiff_text
    assert "sha-r1" not in interdiff_text


def test_review_round_history_strips_crash_signature_findings(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    crash_body = f"{REVIEW_SESSION_SUMMARY_HEADING}\n\nNo verdict was produced."
    round1_decision = {
        "decision": "request_changes",
        "summary": "",
        "required_changes": ["fix the off-by-one", crash_body],
        "findings_channel": "external",
        "reviewed_head_sha": "sha-r1",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round1_dir.mkdir(parents=True)
    (round1_dir / "review-decision.json").write_text(json.dumps(round1_decision), encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(
        json.dumps(round1_decision), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "fix the off-by-one" in packet
    assert crash_body not in packet
    assert REVIEW_SESSION_SUMMARY_HEADING not in packet


def test_review_same_head_terminal_verdict_surfaces_findings(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    decision_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "summary": "the null check is still missing",
                "required_changes": ["add null check in validate()", "cover empty input"],
                "reviewed_head_sha": "sha-abc123",
            }
        ),
        encoding="utf-8",
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "same head" in packet.lower()
    assert "the null check is still missing" in packet
    assert "add null check in validate()" in packet
    assert "cover empty input" in packet
    assert not (decision_dir / "interdiff.patch").exists()
    assert "No interdiff is needed" in packet


def test_review_round_history_shows_approved_round_required_changes_with_summary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    round1_decision = {
        "decision": "approved",
        "summary": "looks good overall, one leftover item",
        "required_changes": ["leftover from earlier: tighten the input regex"],
        "reviewed_head_sha": "sha-r1",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round1_dir.mkdir(parents=True)
    (round1_dir / "review-decision.json").write_text(json.dumps(round1_decision), encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(
        json.dumps(round1_decision), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "leftover from earlier: tighten the input regex" in packet
    assert "looks good overall, one leftover item" in packet
    assert "_No findings recorded for this round._" not in packet


def test_review_round_history_shows_approved_round_required_changes_without_summary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    round1_decision = {
        "decision": "approved",
        "summary": "",
        "required_changes": ["leftover finding: add a test for the empty-input case"],
        "reviewed_head_sha": "sha-r1",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round1_dir.mkdir(parents=True)
    (round1_dir / "review-decision.json").write_text(json.dumps(round1_decision), encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(
        json.dumps(round1_decision), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "leftover finding: add a test for the empty-input case" in packet
    assert "_No findings recorded for this round._" not in packet


def test_review_round_history_shows_blocked_round_required_changes_with_summary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    round1_decision = {
        "decision": "blocked",
        "summary": "blocked pending an external dependency update",
        "required_changes": ["blocked-round finding: pin the vendored SDK version"],
        "reviewed_head_sha": "sha-r1",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round1_dir.mkdir(parents=True)
    (round1_dir / "review-decision.json").write_text(json.dumps(round1_decision), encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(
        json.dumps(round1_decision), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "blocked-round finding: pin the vendored SDK version" in packet
    assert "blocked pending an external dependency update" in packet
    assert "_No findings recorded for this round._" not in packet


def test_review_round_history_shows_blocked_round_required_changes_without_summary(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    round1_decision = {
        "decision": "blocked",
        "summary": "",
        "required_changes": ["blocked-round finding: rotate the leaked credential"],
        "reviewed_head_sha": "sha-r1",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round1_dir.mkdir(parents=True)
    (round1_dir / "review-decision.json").write_text(json.dumps(round1_decision), encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(
        json.dumps(round1_decision), encoding="utf-8"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "blocked-round finding: rotate the leaked credential" in packet
    assert "_No findings recorded for this round._" not in packet


def test_review_round_history_falls_back_when_round_dir_unreadable(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    decision_dir = paths.prs / "pr-456"
    flat_decision = {
        "decision": "request_changes",
        "summary": "fallback summary text",
        "required_changes": ["fallback finding: fix the retry loop"],
        "reviewed_head_sha": "sha-r1",
    }
    round1_dir = decision_dir / "rounds" / "round-1"
    round1_dir.mkdir(parents=True)
    (decision_dir / "review-decision.json").write_text(json.dumps(flat_decision), encoding="utf-8")
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Prior review" in packet
    assert "fallback finding: fix the retry loop" in packet


def test_review_prompt_uses_fenced_json_verdict(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is True
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    packet_text = packet.read_text(encoding="utf-8")

    assert "```json" in packet_text, "fenced JSON verdict block not found in packet"
    assert '"decision"' in packet_text
    assert '"summary"' in packet_text
    assert '"required_changes"' in packet_text
    assert "$decision_command" not in packet_text
    assert "charlie verdict" not in packet_text


def _round2_app_with_archived_round1(tmp_path: Path) -> tuple[OrchestratorApp, FakeGitHub, Path]:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = ROUND2_PR_DIFF
    fake_gh.compare_diff_overrides[(ROUND1_HEAD, "sha-abc123")] = BASE_NOISE_COMPARE_DIFF
    decision_dir = paths.prs / "pr-456"
    plant_round1(decision_dir)
    return OrchestratorApp(tmp_path, paths, config, fake_gh), fake_gh, decision_dir


def test_review_round2_incremental_interdiff_is_pr_relative(tmp_path: Path) -> None:
    app, fake_gh, decision_dir = _round2_app_with_archived_round1(tmp_path)
    assert "base_noise.txt" in (fake_gh.compare_diff(ROUND1_HEAD, "sha-abc123") or "")

    result = app.review(456)

    assert result.ok is True
    interdiff_text = (decision_dir / "interdiff.patch").read_text(encoding="utf-8")
    assert interdiff_text == (
        "diff --git a/three.py b/three.py\n"
        "--- /dev/null\n"
        "+++ b/three.py\n"
        "@@ -0,0 +1,1 @@\n"
        "+hello\n"
    )
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "interdiff.patch" in packet
    assert "base_noise" not in packet
    assert "base_noise" not in interdiff_text


def test_review_round2_requires_only_hunk_shifts_listed_unchanged(tmp_path: Path) -> None:
    app, _fake_gh, decision_dir = _round2_app_with_archived_round1(tmp_path)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    unchanged_start = packet.index("Files unchanged since round 1")
    unchanged_block = packet[unchanged_start : packet.index("## CI status")]
    assert "`one.py`" in unchanged_block
    assert "`two.py`" in unchanged_block
    assert "three.py" not in unchanged_block
    assert "base_noise" not in unchanged_block
    assert "the full diff remains authoritative" not in packet
    assert "keep the round-1 assessment" in packet


def test_review_round2_incremental_procedure_renders(tmp_path: Path) -> None:
    app, _fake_gh, decision_dir = _round2_app_with_archived_round1(tmp_path)

    result = app.review(456)

    assert result.ok is True
    packet = (decision_dir / "review-prompt.md").read_text(encoding="utf-8")
    assert "## Incremental review procedure" in packet
    assert "resolved, still present, or regressed" in packet
    assert "Do not re-review the unchanged files" in packet
    assert "base_noise" not in packet
