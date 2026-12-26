from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from _review_fixtures import _stale_ci_pr, _write_review_packet, _review_queue_app
from charlie_work.instrumentation import query_events
from charlie_work.state import load_state, save_state
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def _body_sha256(body: str | None) -> str:
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_DIFF = (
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

_PR_NUMBER = 456
_ISSUE_NUMBER = 123
_OLD_BODY = "Closes #123.\n\nStale description the verdict was recorded against."
_NEW_BODY = "Closes #123.\n\nTests: corrected description after body-only rework."


def _request_changes_decision(
    reviewed_head_sha: str,
    *,
    reviewed_body_sha256: str | None = _body_sha256(_OLD_BODY),
    patch_id: str | None = None,
) -> dict:
    decision = {
        "decision": "request_changes",
        "escalated": False,
        "reviewed_head_sha": reviewed_head_sha,
        "carried_forward_from": [],
        "required_changes": ["Update the PR body to reflect the current head."],
        "summary": "the PR description misstates the change; fix the body text",
    }
    if patch_id is not None:
        decision["reviewed_patch_id"] = patch_id
    if reviewed_body_sha256 is not None:
        decision["reviewed_body_sha256"] = reviewed_body_sha256
    return decision


def test_carry_forward_skipped_when_request_changes_body_drifted(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    old_head = "sha-abc123"
    new_head = "sha-rebased123"
    patch_id = _calculate_patch_id(_DIFF)
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, new_head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    app.gh.diffs[_PR_NUMBER] = _DIFF
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        new_head,
        _request_changes_decision(old_head, patch_id=patch_id),
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == [
        {
            "pr": _PR_NUMBER,
            "issue": _ISSUE_NUMBER,
            "packet_head_sha": new_head,
            "decision": "stale",
            "reviewed_head_sha": old_head,
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        }
    ]

    decision = json.loads(
        (app.paths.prs / f"pr-{_PR_NUMBER}" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == old_head
    assert "carry_forward_tier" not in decision

    assert query_events(app.paths.state_file, kind="verdict_carried_forward_clean_rebase") == []
    assert query_events(app.paths.state_file, kind="verdict_carried_forward_line_content") == []
    assert (
        query_events(app.paths.state_file, kind="stranded_request_changes_rework_requested") == []
    )
    requeue_events = query_events(
        app.paths.state_file, kind="request_changes_body_changed_requeued"
    )
    assert len(requeue_events) == 1
    assert requeue_events[0]["payload"]["pr_number"] == _PR_NUMBER
    assert requeue_events[0]["payload"]["issue_number"] == _ISSUE_NUMBER
    assert requeue_events[0]["payload"]["reviewed_head_sha"] == old_head


def test_same_head_body_drift_queues_review_not_rework(tmp_path: Path) -> None:
    head = "sha-live-head"
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    _write_review_packet(tmp_path, _PR_NUMBER, head, _request_changes_decision(head))

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == [
        {
            "pr": _PR_NUMBER,
            "issue": _ISSUE_NUMBER,
            "packet_head_sha": head,
            "decision": "stale",
            "reviewed_head_sha": head,
            "mergeable": None,
            "mergeStateStatus": "CLEAN",
        }
    ]

    state = load_state(app.paths.state_file)
    assert state["issues"].get(str(_ISSUE_NUMBER), {}).get("status") != "rework_requested"
    assert (
        query_events(app.paths.state_file, kind="stranded_request_changes_rework_requested") == []
    )
    assert not (app.paths.prs / f"pr-{_PR_NUMBER}" / "rework-prompt.md").exists()
    assert (_ISSUE_NUMBER, app.config.labels.needs_rework) not in app.gh.labels_added

    requeue_events = query_events(
        app.paths.state_file, kind="request_changes_body_changed_requeued"
    )
    assert len(requeue_events) == 1


def test_same_head_body_drift_requeue_deduped(tmp_path: Path) -> None:
    head = "sha-live-head"
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    _write_review_packet(tmp_path, _PR_NUMBER, head, _request_changes_decision(head))

    first = app.review_queue()
    second = app.review_queue()

    assert len(first.data["queue"]) == 1
    assert len(second.data["queue"]) == 1
    requeue_events = query_events(
        app.paths.state_file, kind="request_changes_body_changed_requeued"
    )
    assert len(requeue_events) == 1


def test_same_head_unchanged_body_still_reroutes_to_rework(tmp_path: Path) -> None:
    head = "sha-live-head"
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        head,
        _request_changes_decision(head, reviewed_body_sha256=_body_sha256(_NEW_BODY)),
    )
    state = load_state(app.paths.state_file)
    state["issues"][str(_ISSUE_NUMBER)] = {"number": _ISSUE_NUMBER, "status": "reviewing"}
    save_state(app.paths.state_file, state)

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    state_after = load_state(app.paths.state_file)
    assert state_after["issues"][str(_ISSUE_NUMBER)]["status"] == "rework_requested"
    assert (
        len(query_events(app.paths.state_file, kind="stranded_request_changes_rework_requested"))
        == 1
    )
    assert query_events(app.paths.state_file, kind="request_changes_body_changed_requeued") == []


def test_carry_forward_applies_when_body_unchanged(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    old_head = "sha-abc123"
    new_head = "sha-rebased123"
    patch_id = _calculate_patch_id(_DIFF)
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, new_head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    app.gh.diffs[_PR_NUMBER] = _DIFF
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        new_head,
        _request_changes_decision(
            old_head,
            patch_id=patch_id,
            reviewed_body_sha256=_body_sha256(_NEW_BODY),
        ),
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    decision = json.loads(
        (app.paths.prs / f"pr-{_PR_NUMBER}" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == new_head
    assert decision["carry_forward_tier"] == "patch-id"
    carry_events = query_events(app.paths.state_file, kind="verdict_carried_forward_clean_rebase")
    assert len(carry_events) == 1
    assert query_events(app.paths.state_file, kind="request_changes_body_changed_requeued") == []


def test_carry_forward_applies_when_body_baseline_missing(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    old_head = "sha-abc123"
    new_head = "sha-rebased123"
    patch_id = _calculate_patch_id(_DIFF)
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, new_head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    app.gh.diffs[_PR_NUMBER] = _DIFF
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        new_head,
        _request_changes_decision(old_head, patch_id=patch_id, reviewed_body_sha256=None),
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    decision = json.loads(
        (app.paths.prs / f"pr-{_PR_NUMBER}" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == new_head
    assert decision["carry_forward_tier"] == "patch-id"
    assert (
        len(query_events(app.paths.state_file, kind="verdict_carried_forward_clean_rebase")) == 1
    )


def test_approved_verdict_carries_forward_across_body_change(tmp_path: Path) -> None:
    from charlie_work.janitor import _calculate_patch_id

    old_head = "sha-abc123"
    new_head = "sha-rebased123"
    patch_id = _calculate_patch_id(_DIFF)
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, new_head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    app.gh.diffs[_PR_NUMBER] = _DIFF
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        new_head,
        {
            "decision": "approved",
            "reviewed_head_sha": old_head,
            "reviewed_patch_id": patch_id,
            "reviewed_body_sha256": _body_sha256(_OLD_BODY),
            "carried_forward_from": [],
            "summary": "looks good",
        },
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    decision = json.loads(
        (app.paths.prs / f"pr-{_PR_NUMBER}" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["reviewed_head_sha"] == new_head
    assert decision["carry_forward_tier"] == "patch-id"
    assert (
        len(query_events(app.paths.state_file, kind="verdict_carried_forward_clean_rebase")) == 1
    )
    assert query_events(app.paths.state_file, kind="request_changes_body_changed_requeued") == []


def test_same_head_legacy_verdict_still_reroutes_to_rework(tmp_path: Path) -> None:
    head = "sha-live-head"
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, head)
    pr["body"] = _NEW_BODY

    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    _write_review_packet(
        tmp_path,
        _PR_NUMBER,
        head,
        _request_changes_decision(head, reviewed_body_sha256=None),
    )

    result = app.review_queue()

    assert result.ok is True
    assert result.data["queue"] == []
    state_after = load_state(app.paths.state_file)
    assert state_after["issues"][str(_ISSUE_NUMBER)]["status"] == "rework_requested"


def test_applied_body_outcome_requeues_review_and_is_not_restranded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import rework_outcome
    from charlie_work.config import WORKER_OUTCOME_FILENAME
    from charlie_work.worktree import worktree_path_for_branch

    from _rework_dispatch_fixtures import _wg

    head = "sha-live-head"
    branch = f"agent/issue-{_ISSUE_NUMBER}-fix"
    pr = _stale_ci_pr(_PR_NUMBER, _ISSUE_NUMBER, head)
    pr["body"] = _OLD_BODY
    app = _review_queue_app(tmp_path, prs=[pr], dry_run=False)
    _write_review_packet(tmp_path, _PR_NUMBER, head, _request_changes_decision(head))

    monkeypatch.setattr(rework_outcome, "remote_branch_head_sha", lambda *_a: head)
    worktrees_dir = tmp_path / "worktrees"
    worktree = worktree_path_for_branch(tmp_path, branch, worktrees_dir)
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / WORKER_OUTCOME_FILENAME).write_text(
        json.dumps(
            {"push_succeeded": True, "pr_created": False, "head_sha": head, "pr_body": _NEW_BODY}
        ),
        encoding="utf-8",
    )
    state = load_state(app.paths.state_file)
    state["issues"][str(_ISSUE_NUMBER)] = {
        "number": _ISSUE_NUMBER,
        "status": "rework_requested",
        "branch_name": branch,
    }
    save_state(app.paths.state_file, state)

    rework_outcome.apply_rework_worker_outcome(
        app.gh,
        repo_root=tmp_path,
        worktrees_dir=worktrees_dir,
        sessions_dir=tmp_path / "sessions",
        state_file=app.paths.state_file,
        write_gate=_wg(app.paths.state_file),
        issue_number=_ISSUE_NUMBER,
        pr_number=_PR_NUMBER,
    )
    applied = query_events(app.paths.state_file, kind="rework_outcome_applied")
    assert len(applied) == 1
    assert applied[0]["payload"]["body_updated"] is True
    assert app.gh.prs[0]["body"] == _NEW_BODY
    assert app.gh.prs[0]["headRefOid"] == head

    state = load_state(app.paths.state_file)
    state["issues"][str(_ISSUE_NUMBER)]["status"] = "reviewing"
    save_state(app.paths.state_file, state)

    for _ in range(2):
        result = app.review_queue()
        assert result.ok is True
        assert [(q["pr"], q["decision"], q["packet_head_sha"]) for q in result.data["queue"]] == [
            (_PR_NUMBER, "stale", head)
        ]
        issue = load_state(app.paths.state_file)["issues"][str(_ISSUE_NUMBER)]
        assert issue["status"] == "reviewing"

    assert (
        query_events(app.paths.state_file, kind="stranded_request_changes_rework_requested") == []
    )
    assert (_ISSUE_NUMBER, app.config.labels.needs_rework) not in app.gh.labels_added
