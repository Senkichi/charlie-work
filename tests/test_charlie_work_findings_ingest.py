from __future__ import annotations

import json
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from pathlib import Path
from _fakes_github import FakeGitHub
from charlie_work.config import (
    OrchestratorConfig,
    ReviewConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.verdict_parsing import REVIEW_SESSION_SUMMARY_HEADING
from charlie_work.workflow import (
    ORCHESTRATOR_COMMENT_MARKER,
    OrchestratorApp,
)
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_orchestrator_own_comment_is_not_reingested_as_external_finding(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    app._comment_pr(456, "## Request changes\n\nThe retry wrapper swallows the type.")
    posted_body = (pr_dir / "review-comment.md").read_text(encoding="utf-8")
    assert "Request changes" in posted_body, "sanity: the summary survived stamping"

    fake_gh.pr_external_issue_comments[456] = [
        {"body": posted_body, "user": {"login": "orchestrator-operator", "type": "User"}},
        {
            "body": "The migration needs a rollback path before this can land.",
            "user": {"login": "a-real-human", "type": "User"},
        },
    ]

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision["required_changes"] == ["keep me"]
    external = decision["external_findings"]

    assert not any("retry wrapper swallows the type" in item for item in external)
    assert any("rollback path" in item for item in external)


def test_human_quote_reply_to_orchestrator_comment_is_still_ingested(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-456"
    pr_dir.mkdir(parents=True, exist_ok=True)
    app._comment_pr(456, "## Request changes\n\nThe retry wrapper swallows the type.")
    posted_body = (pr_dir / "review-comment.md").read_text(encoding="utf-8")

    quoted = "\n".join(f"> {line}" for line in posted_body.splitlines())
    human_reply = f"{quoted}\n\nAgreed, and separately: the migration needs a rollback path."
    assert ORCHESTRATOR_COMMENT_MARKER in human_reply, (
        "sanity: the quote really does carry the marker -- otherwise this test "
        "would pass without exercising the prefix-vs-substring distinction"
    )
    assert not human_reply.startswith(ORCHESTRATOR_COMMENT_MARKER)

    fake_gh.pr_external_issue_comments[456] = [
        {"body": posted_body, "user": {"login": "orchestrator-operator", "type": "User"}},
        {"body": human_reply, "user": {"login": "a-real-human", "type": "User"}},
    ]

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert decision["required_changes"] == ["keep me"]
    external = decision["external_findings"]

    assert any("rollback path" in item for item in external)
    assert not any(item.lstrip().startswith(ORCHESTRATOR_COMMENT_MARKER) for item in external)


def test_worker_rework_reply_is_not_ingested_as_external_finding(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()

    rework_sha = "rework-head-sha"
    fake_gh.pr_head_shas[456] = rework_sha
    fake_gh.commits[rework_sha] = {
        "parents": [{"sha": "base-sha"}],
        "commit": {
            "author": {
                "name": "worker",
                "email": "w@example.test",
                "date": "2026-08-10T10:00:00Z",
            },
            "committer": {
                "name": "worker",
                "email": "w@example.test",
                "date": "2026-08-10T10:00:00Z",
            },
        },
    }

    human_finding = "The migration script drops the index without a guard."
    worker_reply = (
        "Reworked in rework-head-sha. Summary of the changes addressing each "
        "point: added the missing rollback path and a regression test."
    )
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": human_finding,
            "user": {"login": "operator", "type": "User"},
            "created_at": "2026-08-09T12:00:00Z",
        },
        {
            "body": worker_reply,
            "user": {"login": "operator", "type": "User"},
            "created_at": "2026-08-10T10:05:00Z",
        },
    ]

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    changes = decision["required_changes"]
    external = decision.get("external_findings", [])

    assert not any("Reworked in rework-head-sha" in item for item in external), (
        "worker rework reply must not be ingested as an external finding"
    )
    assert any("migration script drops the index" in item for item in external), (
        "genuine human comment before the reviewed head must still be ingested"
    )
    assert "keep me" in changes


def test_human_comment_in_before_to_reviewed_at_gap_surfaces_next_round(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(review=ReviewConfig(max_rework_cycles=10))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()

    base = datetime.now(UTC)
    round1_commit_dt = base - timedelta(hours=2)
    gap_comment_dt = base - timedelta(hours=1)
    gap_finding = "Gap comment: the rollback path leaks a file handle on early return."

    round1_sha = "round1-head-sha"
    fake_gh.pr_head_shas[456] = round1_sha
    fake_gh.commits[round1_sha] = {
        "parents": [{"sha": "base-sha"}],
        "commit": {
            "author": {
                "name": "worker",
                "email": "w@example.test",
                "date": round1_commit_dt.isoformat(),
            },
            "committer": {
                "name": "worker",
                "email": "w@example.test",
                "date": round1_commit_dt.isoformat(),
            },
        },
    }
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": gap_finding,
            "user": {"login": "operator", "type": "User"},
            "created_at": gap_comment_dt.isoformat(),
        },
    ]

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    r1 = app.record_review(
        456,
        "request_changes",
        summary="round 1",
        required_changes=["internal-1"],
        verdict_provenance="fresh_llm_review",
    )
    assert r1.ok is True
    d1 = json.loads((paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8"))
    assert not any("Gap comment" in c for c in d1["required_changes"]), (
        "gap comment must be excluded by `before` in round 1 "
        "(it is strictly after the round-1 head commit)"
    )
    assert d1.get("before") == round1_commit_dt.isoformat(), (
        "round-1 decision must persist the `before` upper bound for round-2 contiguity"
    )

    round2_commit_dt = base
    round2_sha = "round2-head-sha"
    fake_gh.pr_head_shas[456] = round2_sha
    fake_gh.commits[round2_sha] = {
        "parents": [{"sha": round1_sha}],
        "commit": {
            "author": {
                "name": "worker",
                "email": "w@example.test",
                "date": round2_commit_dt.isoformat(),
            },
            "committer": {
                "name": "worker",
                "email": "w@example.test",
                "date": round2_commit_dt.isoformat(),
            },
        },
    }

    r2 = app.record_review(
        456,
        "request_changes",
        summary="round 2",
        required_changes=["internal-2"],
        verdict_provenance="fresh_llm_review",
    )
    assert r2.ok is True
    d2 = json.loads((paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8"))
    changes2 = d2["required_changes"]
    external2 = d2.get("external_findings", [])

    assert any("Gap comment" in c for c in external2), (
        "human comment in the (before, reviewed_at] gap must surface in the next "
        "round, not be silently dropped forever"
    )
    assert "internal-2" in changes2


def test_human_quote_reply_to_a_crash_summary_is_still_ingested(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    quoted_reply = (
        f"> {REVIEW_SESSION_SUMMARY_HEADING}\n"
        "> \n"
        "> The automated reviewer ran for 4 turns...\n"
        "\n"
        "This looks like a session crash, not a real review -- can we re-run it?"
    )
    fake_gh.pr_external_issue_comments[456] = [
        {
            "body": quoted_reply,
            "user": {"login": "a-real-human", "type": "User"},
            "created_at": "2026-08-09T12:00:00Z",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        "request_changes",
        summary="internal summary",
        required_changes=["keep me"],
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True
    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    external = decision.get("external_findings", [])
    assert any("can we re-run it" in item for item in external), (
        "a genuine human reply quoting a crash summary must still be ingested"
    )
