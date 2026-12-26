from __future__ import annotations

import hashlib
import json
from pathlib import Path

from _fakes_github import FakeGitHub
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401

from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp


def _body_sha256(body: str | None) -> str:
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_record_review_persists_reviewed_body_sha256(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="fix the PR description",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    expected = _body_sha256(fake_gh.prs[0]["body"])
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_source"] == "live"
    assert decision["reviewed_body_sha256"] == expected
    assert load_state(paths.state_file)["prs"]["456"]["reviewed_body_sha256"] == expected


def test_record_review_body_baseline_comes_from_packet(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,2 +1,2 @@\n"
        " line1\n"
        "-line2\n"
        "+line2 fixed\n"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True

    packet_body = fake_gh.prs[0]["body"]
    fake_gh.prs[0]["body"] = "Closes #123\n\nTests: corrected after packet gen."

    result = app.record_review(
        456,
        "request_changes",
        summary="fix the PR description",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_source"] == "packet"
    assert decision["reviewed_body_sha256"] == _body_sha256(packet_body)
    assert decision["reviewed_body_sha256"] != _body_sha256(fake_gh.prs[0]["body"])


def test_body_only_rework_clears_janitor_no_op_gate(tmp_path: Path) -> None:
    from _janitor_fixtures import _config
    from charlie_work.janitor import run_janitor

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,2 +1,2 @@\n"
        " line1\n"
        "-line2\n"
        "+line2 fixed\n"
    )
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    review_result = app.review(456)
    assert review_result.ok is True
    result = app.record_review(
        456,
        "request_changes",
        summary="the PR description misstates the diff; fix the body text",
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True

    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    pr_state = load_state(paths.state_file)["prs"]["456"]
    janitor_config = _config()

    verdict = run_janitor(
        fake_gh.pr_view(456),
        fake_gh.pr_checks(456),
        janitor_config,
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=fake_gh.pr_diff(456),
        review_decision=decision,
    )
    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)

    new_body = tmp_path / "reworked-body.md"
    new_body.write_text(
        "Closes #123\n\nTests: regression coverage added -- description corrected.",
        encoding="utf-8",
    )
    fake_gh.pr_edit(456, new_body)

    verdict = run_janitor(
        fake_gh.pr_view(456),
        fake_gh.pr_checks(456),
        janitor_config,
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=fake_gh.pr_diff(456),
        review_decision=decision,
    )
    assert verdict.ok is True, (
        f"Expected the body-only rework to satisfy the gate, got {verdict.failures}"
    )
    assert not verdict.is_no_op_rework
    assert not any("unchanged since request_changes verdict" in f for f in verdict.failures)
