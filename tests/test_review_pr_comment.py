from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.config import OrchestratorConfig, ReviewConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import ORCHESTRATOR_COMMENT_MARKER, OrchestratorApp

from _fakes_github import FakeGitHub
from _review_fixtures import _PR_NUMBER


def _body_after_marker(body: str) -> str:
    assert body.startswith(ORCHESTRATOR_COMMENT_MARKER + "\n")
    return body[len(ORCHESTRATOR_COMMENT_MARKER) + 1 :]


class _CapturingGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.captured_comments: list[tuple[int, str]] = []

    def pr_comment(self, number: int, body_file: Path) -> None:
        self.captured_comments.append((number, body_file.read_text(encoding="utf-8")))


def _app_with_config(tmp_path: Path, config: OrchestratorConfig) -> tuple[OrchestratorApp, Any]:
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}),
        encoding="utf-8",
    )
    fake_gh = _CapturingGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, fake_gh


def _record_decision(
    app: OrchestratorApp,
    fake_gh: _CapturingGitHub,
    *,
    decision: str,
    head: str,
    summary: str,
    required_changes: list[str] | None = None,
    comment: bool = False,
):
    fake_gh.pr_head_shas[_PR_NUMBER] = head
    result = app.record_review(
        _PR_NUMBER,
        decision,
        summary=summary,
        required_changes=required_changes or [],
        comment=comment,
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True, result.message
    return result


def test_ac4_two_rounds_each_produce_one_comment_with_matching_round_header(
    tmp_path: Path,
) -> None:
    app, fake_gh = _app_with_config(tmp_path, OrchestratorConfig())

    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-r1",
        summary="round one summary",
        required_changes=["round one change"],
    )
    assert len(fake_gh.captured_comments) == 1
    number1, body1 = fake_gh.captured_comments[0]
    assert number1 == _PR_NUMBER
    assert _body_after_marker(body1).startswith("## Fleet review - round 1 - request_changes")
    assert "round one summary" in body1
    assert "round one change" in body1

    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-r2",
        summary="round two summary",
        required_changes=["round two change"],
    )
    assert len(fake_gh.captured_comments) == 2
    number2, body2 = fake_gh.captured_comments[1]
    assert number2 == _PR_NUMBER
    assert _body_after_marker(body2).startswith("## Fleet review - round 2 - request_changes")
    assert "round two summary" in body2
    assert "round two change" in body2
    assert fake_gh.captured_comments[0] == (number1, body1)


def test_ac4_escalated_request_changes_produces_zero_new_comment_calls(
    tmp_path: Path,
) -> None:
    app, fake_gh = _app_with_config(tmp_path, OrchestratorConfig())

    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-1",
        summary="s1",
        required_changes=["c1"],
    )
    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-2",
        summary="s2",
        required_changes=["c2"],
    )
    assert len(fake_gh.captured_comments) == 2, "both below-cap rounds must comment"

    result3 = _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-3",
        summary="s3",
        required_changes=["c3"],
    )
    assert result3.data["escalated"] is True, "third advanced-head verdict must escalate"
    assert len(fake_gh.captured_comments) == 2, (
        "an escalated verdict must produce zero NEW comment calls from this "
        "gate -- the rework-cap/rescue paths already comment on escalation "
        "elsewhere, so this gate double-posting would duplicate that notice"
    )


def test_ac4_approved_decision_produces_exactly_one_comment_call(tmp_path: Path) -> None:
    app, fake_gh = _app_with_config(tmp_path, OrchestratorConfig())

    _record_decision(
        app,
        fake_gh,
        decision="approved",
        head="sha-approved",
        summary="looks good, shipping it",
    )

    assert len(fake_gh.captured_comments) == 1
    number, body = fake_gh.captured_comments[0]
    assert number == _PR_NUMBER
    assert _body_after_marker(body).startswith("## Fleet review - round 1 - approved")
    assert "looks good, shipping it" in body


def test_ac4_derived_required_changes_renders_summary_once_not_twice(
    tmp_path: Path,
) -> None:
    app, fake_gh = _app_with_config(tmp_path, OrchestratorConfig())

    summary = "The retry loop never bounds its backoff; add a max-attempts cap."
    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-derived",
        summary=summary,
        required_changes=[],
    )

    assert len(fake_gh.captured_comments) == 1
    body = _body_after_marker(fake_gh.captured_comments[0][1])
    assert body.startswith("## Fleet review - round 1 - request_changes")
    assert body.count(summary) == 1, "derived summary text must appear exactly once"
    assert "### Required changes" not in body


def test_ac4_blocked_decision_produces_exactly_one_comment_call(tmp_path: Path) -> None:
    app, fake_gh = _app_with_config(tmp_path, OrchestratorConfig())

    _record_decision(
        app,
        fake_gh,
        decision="blocked",
        head="sha-blocked",
        summary="security concern, do not merge",
        required_changes=["explain the auth bypass"],
    )

    assert len(fake_gh.captured_comments) == 1
    number, body = fake_gh.captured_comments[0]
    assert number == _PR_NUMBER
    assert _body_after_marker(body).startswith("## Fleet review - round 1 - blocked")
    assert "security concern, do not merge" in body
    assert "explain the auth bypass" in body


def test_review_config_post_verdict_comment_defaults_true() -> None:
    assert ReviewConfig().post_verdict_comment is True


def test_ac5_config_false_suppresses_automatic_comment(tmp_path: Path) -> None:
    config = OrchestratorConfig(review=ReviewConfig(post_verdict_comment=False))
    app, fake_gh = _app_with_config(tmp_path, config)

    _record_decision(
        app,
        fake_gh,
        decision="approved",
        head="sha-quiet",
        summary="quiet approval",
    )

    assert fake_gh.captured_comments == [], (
        "post_verdict_comment=False must suppress the automatic comment "
        "when the caller did not force it on"
    )


def test_ac5_comment_force_on_still_posts_when_config_disabled(tmp_path: Path) -> None:
    config = OrchestratorConfig(review=ReviewConfig(post_verdict_comment=False))
    app, fake_gh = _app_with_config(tmp_path, config)

    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-forced",
        summary="forced comment",
        required_changes=["fix it"],
        comment=True,
    )

    assert len(fake_gh.captured_comments) == 1
    assert _body_after_marker(fake_gh.captured_comments[0][1]).startswith(
        "## Fleet review - round 1 - request_changes"
    )


def test_ac5_existing_comment_true_path_still_works_with_default_config(
    tmp_path: Path,
) -> None:
    app, fake_gh = _app_with_config(tmp_path, OrchestratorConfig())

    _record_decision(
        app,
        fake_gh,
        decision="request_changes",
        head="sha-both",
        summary="both signals on",
        required_changes=["still one comment"],
        comment=True,
    )

    assert len(fake_gh.captured_comments) == 1
