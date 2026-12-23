from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from _cli_fixtures import _make_repo
from _fakes_github import FakeGitHub
from _review_fixtures import _round_archive_app, _write_review_packet
from charlie_work import cli
from charlie_work.janitor import _calculate_patch_id, _diff_content_signature


_PR_NUMBER = 456
_LIVE_HEAD = "sha-abc123"
_STATE_REL = Path(".var") / "charlie-work" / "state.json"


def _cli_repo_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, FakeGitHub]:
    fake_gh = FakeGitHub()
    monkeypatch.setattr(cli, "GitHub", lambda *a, **k: fake_gh)
    return _make_repo(tmp_path), fake_gh


def _run_cli(repo: Path, *extra: str) -> int:
    return cli.main(["--repo", str(repo), "why-charlie-hate", "--pr", str(_PR_NUMBER), *extra])


def _decision_path(repo: Path) -> Path:
    return repo / ".var" / "charlie-work" / "prs" / f"pr-{_PR_NUMBER}" / "review-decision.json"


def _seed_decision(repo: Path, decision: dict[str, Any]) -> bytes:
    pr_dir = repo / ".var" / "charlie-work" / "prs" / f"pr-{_PR_NUMBER}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    path = pr_dir / "review-decision.json"
    path.write_text(json.dumps(decision), encoding="utf-8")
    return path.read_bytes()


def _assert_nothing_mutated(
    repo: Path,
    fake_gh: FakeGitHub,
    decision_before: bytes,
    state_before: bytes,
) -> None:
    assert _decision_path(repo).read_bytes() == decision_before
    assert (repo / _STATE_REL).read_bytes() == state_before
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    assert fake_gh.pr_labels_added == []


def test_cli_rereview_refuses_when_approved_verdict_pinned_to_live_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    decision_before = _seed_decision(
        repo,
        {
            "decision": "approved",
            "reviewed_head_sha": _LIVE_HEAD,
            "verdict_provenance": "fresh_llm_review",
        },
    )
    state_before = (repo / _STATE_REL).read_bytes()

    rc = _run_cli(repo)

    assert rc == 1
    lines = capsys.readouterr().out.strip().splitlines()
    assert "refus" in lines[0]
    assert "still valid" in lines[0]
    assert "refus" in lines[-1]
    _assert_nothing_mutated(repo, fake_gh, decision_before, state_before)


def test_cli_rereview_refuses_when_carry_forward_succeeds_patch_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    diff_text = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        " line2\n"
        "+line3\n"
        " line4\n"
    )
    patch_id = _calculate_patch_id(diff_text)
    old_head = "sha-superseded"
    new_head = "sha-rebased"
    repo, fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    fake_gh.diffs[_PR_NUMBER] = diff_text
    fake_gh.pr_head_shas[_PR_NUMBER] = new_head
    decision_before = _seed_decision(
        repo,
        {
            "decision": "approved",
            "reviewed_head_sha": old_head,
            "reviewed_patch_id": patch_id,
            "carried_forward_from": [],
            "verdict_provenance": "fresh_llm_review",
        },
    )
    state_before = (repo / _STATE_REL).read_bytes()

    rc = _run_cli(repo)

    assert rc == 1
    lines = capsys.readouterr().out.strip().splitlines()
    assert "refus" in lines[0]
    assert "patch-id" in lines[0]
    assert "refus" in lines[-1]
    _assert_nothing_mutated(repo, fake_gh, decision_before, state_before)


def test_cli_rereview_refuses_when_carry_forward_succeeds_line_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reviewed_diff = (
        "diff --git a/file b/file\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " alpha\n"
        " beta\n"
        "+gamma\n"
        " delta\n"
    )
    live_diff = (
        "diff --git a/file b/file\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " alpha\n"
        " beta-updated\n"
        "+gamma\n"
        " delta\n"
    )
    reviewed_patch_id = _calculate_patch_id(reviewed_diff)
    live_patch_id = _calculate_patch_id(live_diff)
    assert reviewed_patch_id != live_patch_id, "fixture must reproduce patch-id drift"
    reviewed_signature = _diff_content_signature(reviewed_diff)
    assert reviewed_signature == _diff_content_signature(live_diff)

    repo, fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    fake_gh.diffs[_PR_NUMBER] = live_diff
    fake_gh.pr_head_shas[_PR_NUMBER] = "sha-after-main-advance"
    decision_before = _seed_decision(
        repo,
        {
            "decision": "approved",
            "reviewed_head_sha": "sha-old-head",
            "reviewed_patch_id": reviewed_patch_id,
            "reviewed_changed_lines": list(reviewed_signature.changed_lines),
            "reviewed_changed_files": sorted(reviewed_signature.changed_files),
            "carried_forward_from": [],
            "verdict_provenance": "fresh_llm_review",
        },
    )
    state_before = (repo / _STATE_REL).read_bytes()

    rc = _run_cli(repo)

    assert rc == 1
    lines = capsys.readouterr().out.strip().splitlines()
    assert "refus" in lines[0]
    assert "line-content" in lines[0]
    assert "refus" in lines[-1]
    _assert_nothing_mutated(repo, fake_gh, decision_before, state_before)


def test_cli_rereview_force_regenerates_packet_and_archives_prior_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    fake_gh.pr_head_shas[_PR_NUMBER] = "sha-moved-again"
    pr_dir = repo / ".var" / "charlie-work" / "prs" / f"pr-{_PR_NUMBER}"
    round_one_dir = pr_dir / "rounds" / "round-1"
    round_one_dir.mkdir(parents=True)
    (round_one_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "summary": "looks good",
                "reviewed_head_sha": "sha-original",
                "verdict_provenance": "fresh_llm_review",
            }
        ),
        encoding="utf-8",
    )
    _seed_decision(
        repo,
        {
            "decision": "approved",
            "summary": "looks good",
            "reviewed_head_sha": "sha-carried",
            "carried_forward_from": ["sha-original"],
            "verdict_provenance": "carried_forward",
        },
    )

    rc = _run_cli(repo, "--force-rereview")

    assert rc == 0
    flat = json.loads(_decision_path(repo).read_text(encoding="utf-8"))
    assert flat["decision"] == "pending"
    round_two = json.loads(
        (pr_dir / "rounds" / "round-2" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert round_two["decision"] == "approved"
    assert round_two["reviewed_head_sha"] == "sha-carried"
    state = json.loads((repo / _STATE_REL).read_text(encoding="utf-8"))
    assert not [e for e in state["events"] if e.get("kind") == "verdict_force_voided"]


def test_cli_force_rereview_voids_live_head_request_changes_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    pr_dir = repo / ".var" / "charlie-work" / "prs" / f"pr-{_PR_NUMBER}"
    _seed_decision(
        repo,
        {
            "decision": "request_changes",
            "summary": "fix the thing",
            "required_changes": ["fix the thing"],
            "reviewed_head_sha": _LIVE_HEAD,
            "verdict_provenance": "carried_forward",
        },
    )

    rc = _run_cli(repo, "--force-rereview")

    assert rc == 0
    flat = json.loads(_decision_path(repo).read_text(encoding="utf-8"))
    assert flat["decision"] == "pending"
    archived = json.loads(
        (pr_dir / "rounds" / "round-1" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert archived["decision"] == "request_changes"
    assert archived["reviewed_head_sha"] == _LIVE_HEAD
    state = json.loads((repo / _STATE_REL).read_text(encoding="utf-8"))
    assert state["prs"][str(_PR_NUMBER)]["decision"] == "pending"
    voided = [e for e in state["events"] if e.get("kind") == "verdict_force_voided"]
    assert len(voided) == 1
    assert voided[0]["payload"]["voided_decision"] == "request_changes"
    assert voided[0]["payload"]["voided_reviewed_head_sha"] == _LIVE_HEAD


def test_cli_rereview_proceeds_when_no_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _fake_gh = _cli_repo_app(tmp_path, monkeypatch)

    rc = _run_cli(repo)

    assert rc == 0
    flat = json.loads(_decision_path(repo).read_text(encoding="utf-8"))
    assert flat["decision"] == "pending"


def test_cli_rereview_proceeds_when_decision_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    _seed_decision(repo, {"decision": "pending", "reviewed_head_sha": _LIVE_HEAD})

    rc = _run_cli(repo)

    assert rc == 0


def test_cli_rereview_proceeds_when_verdict_genuinely_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, fake_gh = _cli_repo_app(tmp_path, monkeypatch)
    fake_gh.pr_head_shas[_PR_NUMBER] = "sha-genuinely-new-content"
    fake_gh.diffs[_PR_NUMBER] = (
        "diff --git a/file b/file\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,2 +1,3 @@\n"
        " alpha\n"
        "+entirely-new-line\n"
        " delta\n"
    )
    _seed_decision(
        repo,
        {
            "decision": "approved",
            "reviewed_head_sha": "sha-superseded",
            "reviewed_patch_id": "patch-id-that-does-not-match-live",
            "verdict_provenance": "fresh_llm_review",
        },
    )

    rc = _run_cli(repo)

    assert rc == 0
    flat = json.loads(_decision_path(repo).read_text(encoding="utf-8"))
    assert flat["decision"] == "pending"


def test_review_method_direct_call_is_not_gated(tmp_path: Path) -> None:
    app, _paths = _round_archive_app(tmp_path)
    diff_text = (
        "diff --git a/file b/file\n"
        "index 123..456 100644\n"
        "--- a/file\n"
        "+++ b/file\n"
        "@@ -1,3 +1,4 @@\n"
        " line1\n"
        " line2\n"
        "+line3\n"
        " line4\n"
    )
    app.gh.diffs[_PR_NUMBER] = diff_text
    app.gh.pr_head_shas[_PR_NUMBER] = "sha-rebased"
    pr_dir = _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        "sha-rebased",
        {
            "decision": "approved",
            "reviewed_head_sha": "sha-superseded",
            "reviewed_patch_id": _calculate_patch_id(diff_text),
            "carried_forward_from": [],
            "verdict_provenance": "fresh_llm_review",
        },
    )

    result = app.review(_PR_NUMBER)

    assert result.ok is True
    flat = json.loads((pr_dir / "review-decision.json").read_text(encoding="utf-8"))
    assert flat["decision"] == "pending"


def test_run_command_guard_fires_for_namespace_without_force_attr(
    tmp_path: Path,
) -> None:
    app, _paths = _round_archive_app(tmp_path)
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        _LIVE_HEAD,
        {
            "decision": "approved",
            "reviewed_head_sha": _LIVE_HEAD,
            "verdict_provenance": "fresh_llm_review",
        },
    )

    result = cli.run_command(app, argparse.Namespace(command="why-charlie-hate", pr=_PR_NUMBER))

    assert result.ok is False
    assert "refus" in result.message


def test_rereview_help_documents_the_mutation_and_force_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["why-charlie-hate", "--help"])

    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--force-rereview" in out
    assert "reset" in out
    assert "review" in out

    args = parser.parse_args(["why-charlie-hate", "--pr", str(_PR_NUMBER)])
    assert args.force_rereview is False
    args = parser.parse_args(["why-charlie-hate", "--pr", str(_PR_NUMBER), "--force-rereview"])
    assert args.force_rereview is True
