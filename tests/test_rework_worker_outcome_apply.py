from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _dispatch_rework_config, _wg
from charlie_work import rework_outcome
from charlie_work.config import WORKER_OUTCOME_FILENAME
from charlie_work.github import GitHubError
from charlie_work.paths import runtime_paths
from charlie_work.process_utils import write_worker_terminal_status
from charlie_work.instrumentation import query_events
from charlie_work.rework_outcome import (
    apply_collected_rework_outcomes,
    apply_rework_worker_outcome,
    fresh_completed_worker_outcome,
)
from charlie_work.state import load_state, save_state
from charlie_work.worktree import worktree_path_for_branch


BRANCH = "agent/issue-123-fix-search"
ISSUE_NUMBER = 123
PR_NUMBER = 456
HEAD_SHA = "sha-rework-head"


def _write_worktree_outcome(
    repo_root: Path, worktrees_dir: Path, branch: str, payload: dict[str, Any]
) -> Path:
    worktree_path = worktree_path_for_branch(repo_root, branch, worktrees_dir)
    worktree_path.mkdir(parents=True, exist_ok=True)
    (worktree_path / WORKER_OUTCOME_FILENAME).write_text(json.dumps(payload), encoding="utf-8")
    return worktree_path


def _write_terminal_outcome(
    sessions_dir: Path, issue_number: int, outcome: dict[str, Any]
) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    write_worker_terminal_status(
        sessions_dir / f"issue-{issue_number}.test.terminal.json",
        pid=12345,
        exit_code=0,
        started_at="2026-01-01T00:00:00Z",
        ended_at="2026-01-01T00:05:00Z",
        duration_seconds=300.0,
        worker_outcome=outcome,
    )


def _outcome(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "push_succeeded": True,
        "pr_created": False,
        "head_sha": HEAD_SHA,
        "pr_body": f"Closes #{ISSUE_NUMBER}\n\nReworked per review; suite green.",
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def remote_head(monkeypatch: pytest.MonkeyPatch):
    def _set(sha: str | None) -> None:
        monkeypatch.setattr(rework_outcome, "remote_branch_head_sha", lambda *_a: sha)

    _set(HEAD_SHA)
    return _set


def _apply(
    gh: FakeGitHub,
    tmp_path: Path,
    *,
    worktrees_dir: Path,
    sessions_dir: Path,
    issue_number: int = ISSUE_NUMBER,
    pr_number: int = PR_NUMBER,
) -> None:
    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    apply_rework_worker_outcome(
        gh,
        repo_root=tmp_path,
        worktrees_dir=worktrees_dir,
        sessions_dir=sessions_dir,
        state_file=paths.state_file,
        write_gate=_wg(paths.state_file),
        issue_number=issue_number,
        pr_number=pr_number,
    )


def _state(tmp_path: Path) -> dict[str, Any]:
    config = _dispatch_rework_config()
    return load_state(runtime_paths(tmp_path, config.runtime.state_dir).state_file)


def _events(state: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e.get("payload", {}) for e in state.get("events", []) if e.get("kind") == kind]


def _seed_issue_entry(tmp_path: Path) -> None:
    config = _dispatch_rework_config()
    state_file = runtime_paths(tmp_path, config.runtime.state_dir).state_file
    state = load_state(state_file)
    state["issues"][str(ISSUE_NUMBER)] = {
        "status": "rework_requested",
        "branch_name": BRANCH,
    }
    save_state(state_file, state)


def test_pr_body_produces_exactly_one_pr_edit(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert len(gh.pr_edits) == 1
    assert gh.pr_edits[0][0] == PR_NUMBER
    assert "Closes #123" in gh.pr_edits[0][1]
    assert gh.pr_comments_posted == []
    state = _state(tmp_path)
    applied = _events(state, "rework_outcome_applied")
    assert len(applied) == 1
    assert applied[0]["issue_number"] == ISSUE_NUMBER
    assert applied[0]["pr_number"] == PR_NUMBER
    assert applied[0]["body_updated"] is True


def test_pr_comment_produces_exactly_one_comment(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(
        tmp_path,
        worktrees_dir,
        BRANCH,
        _outcome(pr_body=None, pr_comment="Disagree with finding 2: see commit abc."),
    )

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert len(gh.pr_comments_posted) == 1
    assert gh.pr_comments_posted[0][0] == PR_NUMBER
    assert "Disagree with finding 2" in gh.pr_comments_posted[0][1]
    assert gh.pr_edits == []
    state = _state(tmp_path)
    applied = _events(state, "rework_outcome_applied")
    assert len(applied) == 1
    assert applied[0]["comment_posted"] is True


def test_outcome_read_from_terminal_status_when_worktree_gone(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_terminal_outcome(sessions_dir, ISSUE_NUMBER, _outcome())

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert len(gh.pr_edits) == 1


def test_head_mismatch_produces_no_edit_and_an_event(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())
    remote_head("sha-someone-else-pushed")

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert gh.pr_edits == []
    assert gh.pr_comments_posted == []
    skipped = _events(_state(tmp_path), "rework_outcome_skipped")
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "head_mismatch"


def test_missing_outcome_produces_no_edit_and_an_event(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert gh.pr_edits == []
    assert gh.pr_comments_posted == []
    skipped = _events(_state(tmp_path), "rework_outcome_skipped")
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "no_outcome"


def test_outcome_without_head_sha_is_skipped(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    outcome = _outcome()
    del outcome["head_sha"]
    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, outcome)

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert gh.pr_edits == []
    assert gh.pr_comments_posted == []
    skipped = _events(_state(tmp_path), "rework_outcome_skipped")
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "missing_head_sha"


def test_blocked_outcome_is_not_applied(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(
        tmp_path,
        worktrees_dir,
        BRANCH,
        {"outcome": "blocked", "reason_kind": "ambiguous_scope", "detail": "needs a human"},
    )

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert gh.pr_edits == []
    assert gh.pr_comments_posted == []
    skipped = _events(_state(tmp_path), "rework_outcome_skipped")
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "blocked_outcome"


def test_same_head_is_not_applied_twice(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(
        tmp_path, worktrees_dir, BRANCH, _outcome(pr_comment="verification notes")
    )

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)
    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert len(gh.pr_edits) == 1
    assert len(gh.pr_comments_posted) == 1
    state = _state(tmp_path)
    assert len(_events(state, "rework_outcome_applied")) == 1
    assert state.get("rework_outcome_applied_heads", {}).get(str(ISSUE_NUMBER)) == HEAD_SHA


def test_new_head_reapplies(tmp_path: Path, remote_head) -> None:
    gh = FakeGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome(head_sha="sha-round-2"))
    remote_head("sha-round-2")
    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    assert len(gh.pr_edits) == 2


def test_apply_failure_is_not_marked_applied(tmp_path: Path, remote_head) -> None:
    class FailingEditGitHub(FakeGitHub):
        def pr_edit(self, number: int, body_file: Path) -> None:
            raise GitHubError("gh: boom")

    gh = FailingEditGitHub(repo_root=tmp_path)
    worktrees_dir = tmp_path / "worktrees"
    sessions_dir = tmp_path / "sessions"
    _seed_issue_entry(tmp_path)
    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())

    _apply(gh, tmp_path, worktrees_dir=worktrees_dir, sessions_dir=sessions_dir)

    state = _state(tmp_path)
    assert _events(state, "rework_outcome_applied") == []
    failed = _events(state, "rework_outcome_apply_failed")
    assert len(failed) == 1
    assert "rework_outcome_applied_heads" not in state


def test_route_rework_candidate_applies_outcome_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work.command_result import CommandResult
    from charlie_work.workflow import OrchestratorApp

    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeGitHub(repo_root=tmp_path)
    app = OrchestratorApp(tmp_path, paths, config, gh)
    monkeypatch.setattr(rework_outcome, "remote_branch_head_sha", lambda *_a: HEAD_SHA)

    state = load_state(paths.state_file)
    state["issues"][str(ISSUE_NUMBER)] = {
        "status": "rework_requested",
        "branch_name": BRANCH,
    }
    save_state(paths.state_file, state)

    _write_worktree_outcome(
        tmp_path,
        app._layout.worktrees,
        BRANCH,
        _outcome(pr_comment="notes"),
    )

    monkeypatch.setattr(
        app,
        "review",
        lambda pr_number: CommandResult(False, "blocked", {"pr": pr_number}),
    )

    routed, _ = app._route_rework_candidate_to_review(ISSUE_NUMBER, PR_NUMBER, "sha-reviewed")

    assert routed is False
    assert len(gh.pr_edits) == 1
    assert len(gh.pr_comments_posted) == 1


def test_rendered_rework_prompt_has_no_gh_command(tmp_path: Path) -> None:
    from charlie_work.workflow import OrchestratorApp

    config = _dispatch_rework_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)
    pr = {
        "number": 8,
        "title": "fix x",
        "url": "https://example.test/pull/8",
        "headRefName": "agent/issue-7-x",
    }
    rendered = app._write_rework_prompt(pr, 7, "note").read_text(encoding="utf-8")

    import re

    final_step = rendered.split("## FINAL STEP", 1)[-1]
    assert not re.search(r"\bgh\s", final_step)
    assert "gh pr" not in final_step
    assert ".worker-outcome.json" in final_step
    assert "pr_body" in final_step
    assert "pr_comment" in final_step
    assert "head_sha" in final_step

    bullets = rendered.split("## Required behavior", 1)[-1].split("$section", 1)[0]
    assert ".worker-outcome.json" in bullets
    assert "update the PR body" not in bullets


def test_rework_md_template_source_has_no_gh_command() -> None:
    template = Path(__file__).parent.parent / "src" / "charlie_work" / "prompts" / "rework.md"
    import re

    text = template.read_text(encoding="utf-8")
    assert not re.search(r"\bgh\s", text), "rework.md must not reference a gh command"
    assert "gh pr" not in text


def _fresh_outcome_bed(tmp_path: Path) -> tuple[Path, datetime]:
    worktrees_dir = tmp_path / "worktrees"
    dispatched_at = datetime.now(UTC) - timedelta(hours=1)
    return worktrees_dir, dispatched_at


def _set_mtime(path: Path, when: datetime) -> None:
    ts = when.timestamp()
    os.utime(path, (ts, ts))


def test_fresh_completed_outcome_is_returned(tmp_path: Path) -> None:
    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())

    result = fresh_completed_worker_outcome(
        worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
    )

    assert result is not None
    assert result["head_sha"] == HEAD_SHA
    assert result["push_succeeded"] is True


def test_open_pr_number_makes_the_fate_completed(tmp_path: Path) -> None:
    from charlie_work import worker_fate

    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())
    fates: dict[str, worker_fate.WorkerFate] = {}

    for label, pr_number in (("with_pr", 77), ("no_pr", None)):
        result = fresh_completed_worker_outcome(
            worktree_path,
            issue_number=1,
            live_head_sha=HEAD_SHA,
            dispatched_at=dispatched_at,
            pr_number=pr_number,
            on_fate=lambda fate, label=label: fates.__setitem__(label, fate),
        )
        assert result is not None and result["head_sha"] == HEAD_SHA

    assert isinstance(fates["with_pr"], worker_fate.Completed)
    assert fates["with_pr"].pr_number == 77
    assert not isinstance(fates["no_pr"], worker_fate.Completed)


def test_stale_outcome_is_not_completed(tmp_path: Path) -> None:
    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())
    _set_mtime(worktree_path / WORKER_OUTCOME_FILENAME, dispatched_at - timedelta(minutes=5))

    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
        )
        is None
    )


def test_outcome_at_other_head_is_not_completed(tmp_path: Path) -> None:
    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = _write_worktree_outcome(
        tmp_path, worktrees_dir, BRANCH, _outcome(head_sha="sha-other")
    )

    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
        )
        is None
    )


def test_unpushed_outcome_is_not_completed(tmp_path: Path) -> None:
    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = _write_worktree_outcome(
        tmp_path, worktrees_dir, BRANCH, _outcome(push_succeeded=False)
    )

    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
        )
        is None
    )


def test_blocked_outcome_is_not_completed(tmp_path: Path) -> None:
    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = _write_worktree_outcome(
        tmp_path,
        worktrees_dir,
        BRANCH,
        {
            "outcome": "blocked",
            "reason_kind": "ambiguous_scope",
            "push_succeeded": True,
            "head_sha": HEAD_SHA,
        },
    )

    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
        )
        is None
    )


def test_missing_outcome_or_missing_anchor_is_not_completed(tmp_path: Path) -> None:
    worktrees_dir, dispatched_at = _fresh_outcome_bed(tmp_path)
    worktree_path = worktree_path_for_branch(tmp_path, BRANCH, worktrees_dir)

    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
        )
        is None
    )
    assert (
        fresh_completed_worker_outcome(
            None, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=dispatched_at
        )
        is None
    )

    _write_worktree_outcome(tmp_path, worktrees_dir, BRANCH, _outcome())
    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=None, dispatched_at=dispatched_at
        )
        is None
    )
    assert (
        fresh_completed_worker_outcome(
            worktree_path, issue_number=1, live_head_sha=HEAD_SHA, dispatched_at=None
        )
        is None
    )


def test_apply_collected_rework_outcomes_isolates_route_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def _flaky(_gh: Any, *, issue_number: int, **_kwargs: Any) -> None:
        calls.append(issue_number)
        if issue_number == 1:
            raise RuntimeError("contract breach")

    monkeypatch.setattr(rework_outcome, "apply_rework_worker_outcome", _flaky)

    paths = runtime_paths(tmp_path, "state")
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    apply_collected_rework_outcomes(
        FakeGitHub(repo_root=tmp_path),
        outcome_apply_routes=[(1, 100), (2, 101), (1, 102)],
        repo_root=tmp_path,
        worktrees_dir=tmp_path / "worktrees",
        sessions_dir=tmp_path / "sessions",
        state_file=paths.state_file,
        write_gate=_wg(paths.state_file),
    )

    assert calls == [1, 2, 1]
    failures = query_events(paths.state_file, kind="rework_outcome_apply_failed")
    assert len(failures) == 2
    assert all(f["level"] == "warning" for f in failures)
    assert all("contract breach" in f["payload"]["error"] for f in failures)


def test_apply_collected_rework_outcomes_with_no_routes_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("no route, no apply")

    monkeypatch.setattr(rework_outcome, "apply_rework_worker_outcome", _boom)
    paths = runtime_paths(tmp_path, "state")
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    apply_collected_rework_outcomes(
        FakeGitHub(repo_root=tmp_path),
        outcome_apply_routes=[],
        repo_root=tmp_path,
        worktrees_dir=tmp_path / "worktrees",
        sessions_dir=tmp_path / "sessions",
        state_file=paths.state_file,
        write_gate=_wg(paths.state_file),
    )

    assert not paths.state_file.exists()
    assert query_events(paths.state_file, kind="rework_outcome_apply_failed") == []
