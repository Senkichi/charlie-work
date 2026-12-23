from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from _fakes_github import FakeGitHub
from _reconcile_fixtures import (
    _issue,
    _setup_completed_worktree,
)
from _worktree_fixtures import _git, _init_bare_remote_and_clone
from charlie_work.config import OrchestratorConfig
from charlie_work.devin_shell import SessionRecord
from charlie_work.instrumentation import read_event_log
from charlie_work.reconcile import DriftItem, apply_fixes
from charlie_work.salvage_superseded import (
    REASON_COMMITS_REACHABLE,
    REASON_ISSUE_CLOSED,
    check_salvage_superseded,
    salvage_skip_event_kind,
)
from charlie_work.instrumentation import _LEVEL_BY_KIND
from charlie_work.state import empty_state
from charlie_work.worktree import salvage_branch_reachable_from_main
from charlie_work.write_gate import WriteGate


def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def _make_classify_state(tmp_path: Path) -> tuple[Path, Path]:
    sessions_dir = tmp_path / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    return sessions_dir, state_file


def _write_dead_session_sidecar(
    sessions_dir: Path, issue_number: int, branch: str, worktree_path: Path
) -> None:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    record = SessionRecord(
        issue_number=issue_number,
        branch=branch,
        worktree_path=str(worktree_path),
        prompt_path="/tmp/prompt.md",
        command=("devin", "--prompt-file", "/tmp/prompt.md"),
        pid=None,
        started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        log_path=str(sessions_dir / f"issue-{issue_number}.log"),
        error=None,
    )
    (sessions_dir / f"issue-{issue_number}.json").write_text(
        json.dumps(record.to_dict()), encoding="utf-8"
    )


def _advance_main_past_branch(tmp_path: Path, remote: Path, repo_root: Path, branch: str) -> None:
    _git(repo_root, "push", "origin", branch)
    clone2 = tmp_path / "clone2"
    clone2.mkdir(parents=True, exist_ok=True)
    _git(clone2, "init", "--initial-branch=main")
    _git(clone2, "config", "user.email", "test@example.test")
    _git(clone2, "config", "user.name", "Test User")
    _git(clone2, "config", "commit.gpgSign", "false")
    _git(clone2, "remote", "add", "origin", str(remote))
    _git(clone2, "fetch", "origin")
    _git(clone2, "merge", "--ff-only", f"origin/{branch}")
    (clone2 / "other.txt").write_text("other work\n", encoding="utf-8")
    _git(clone2, "add", "other.txt")
    _git(clone2, "commit", "-m", "unrelated follow-up commit")
    _git(clone2, "push", "origin", "main")


def test_salvage_branch_reachable_from_main_true_when_ancestor(tmp_path: Path) -> None:
    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _worktree_path, branch = _setup_completed_worktree(repo_root, 1241)
    _advance_main_past_branch(tmp_path, remote, repo_root, branch)

    assert salvage_branch_reachable_from_main(repo_root, branch, "main") is True


def test_salvage_branch_reachable_from_main_false_when_not_ancestor(
    tmp_path: Path,
) -> None:
    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _worktree_path, branch = _setup_completed_worktree(repo_root, 1241)
    assert salvage_branch_reachable_from_main(repo_root, branch, "main") is False


def test_salvage_branch_reachable_from_main_false_on_fetch_failure(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "no-remote-clone"
    repo_root.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "init", "--initial-branch=main")
    _git(repo_root, "config", "user.email", "test@example.test")
    _git(repo_root, "config", "user.name", "Test User")
    _git(repo_root, "config", "commit.gpgSign", "false")
    (repo_root / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo_root, "add", "README.md")
    _git(repo_root, "commit", "-m", "initial commit")

    assert salvage_branch_reachable_from_main(repo_root, "agent/issue-1241", "main") is False


def test_check_salvage_superseded_commits_reachable(tmp_path: Path) -> None:
    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _worktree_path, branch = _setup_completed_worktree(repo_root, 1241)
    _advance_main_past_branch(tmp_path, remote, repo_root, branch)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [_issue(1241, [config.labels.in_progress], state="OPEN")]
    gh.prs = []
    gh.pr_create_return = 999

    superseded, reason = check_salvage_superseded(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch=branch,
        base_ref="main",
        issue_number=1241,
        issue=gh.issues[0],
    )
    assert superseded is True
    assert reason == REASON_COMMITS_REACHABLE
    assert salvage_skip_event_kind(reason) == "salvage_skipped_superseded"


def test_check_salvage_superseded_fetches_issue_when_none(tmp_path: Path) -> None:
    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    _worktree_path, branch = _setup_completed_worktree(repo_root, 1241)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [_issue(1241, [config.labels.in_progress], state="CLOSED")]
    gh.prs = []

    superseded, reason = check_salvage_superseded(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch=branch,
        base_ref="main",
        issue_number=1241,
        issue=None,
    )
    assert superseded is True
    assert reason == REASON_ISSUE_CLOSED
    assert salvage_skip_event_kind(reason) == "salvage_skipped_already_landed"


def test_classify_dead_sessions_skips_salvage_when_commits_reachable(
    tmp_path: Path,
) -> None:
    from charlie_work.workflow import _classify_dead_sessions_and_update_throttle_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1241)
    _advance_main_past_branch(tmp_path, remote, repo_root, branch)
    sessions_dir, state_file = _make_classify_state(tmp_path)
    _write_dead_session_sidecar(sessions_dir, 1241, branch, worktree_path)

    config = OrchestratorConfig()
    gh = FakeGitHub(repo_root=repo_root)
    gh.issues = [_issue(1241, [config.labels.in_progress], state="OPEN")]
    gh.prs = []
    gh.pr_create_return = 999

    _classify_dead_sessions_and_update_throttle_state(
        sessions_dir, state_file, gh, config, write_gate=_wg(state_file)
    )

    assert not gh.prs_created, "no vestigial salvage PR should be opened"

    state = json.loads(state_file.read_text(encoding="utf-8"))
    superseded_events = [e for e in state["events"] if e["kind"] == "salvage_skipped_superseded"]
    assert len(superseded_events) == 1
    assert superseded_events[0]["payload"]["issue_number"] == 1241
    assert superseded_events[0]["payload"]["reason"] == REASON_COMMITS_REACHABLE
    assert not [e for e in state["events"] if e["kind"] == "session_salvaged"]


def test_reconcile_salvage_skips_when_issue_closed(tmp_path: Path) -> None:
    from _reconcile_fixtures import FakeGitHub as ReconcileFakeGitHub

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1241)

    config = OrchestratorConfig()
    gh = ReconcileFakeGitHub(
        prs=[],
        issues=[_issue(1241, [config.labels.in_progress], state="CLOSED")],
        repo_root=repo_root,
        pr_create_return=999,
    )

    drift = [
        DriftItem(
            kind="session_unpublished_work_salvaged",
            issue_number=1241,
            pr_number=None,
            detail="salvage",
            fix_actions=("push", "pr_create"),
            remove_labels=(config.labels.in_progress,),
            add_labels=(config.labels.pr_open,),
            branch=branch,
            base_branch="main",
        )
    ]

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"events": []}), encoding="utf-8")
    new_state = apply_fixes(
        gh, empty_state(), drift, config, repo_root=repo_root, state_path=state_path
    )

    assert not gh.prs_created
    remote_refs = _git(remote, "show-ref")
    assert "agent/issue-1241" not in remote_refs.stdout

    assert (1241, config.labels.ready) not in gh.labels_added
    assert (1241, config.labels.pr_open) not in gh.labels_added
    assert (1241, config.labels.in_progress) not in gh.labels_removed

    reconcile_events = [e for e in new_state["events"] if e["kind"] == "reconcile"]
    assert any(
        e["payload"]["kind"] == "session_unpublished_work_salvaged"
        and any("salvage_skipped" in fa for fa in e["payload"]["fix_actions"])
        for e in reconcile_events
    )

    skip_events = [
        e for e in read_event_log(state_path) if e["kind"] == "salvage_skipped_already_landed"
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["payload"]["issue_number"] == 1241
    assert skip_events[0]["payload"]["reason"] == REASON_ISSUE_CLOSED


def test_reconcile_salvage_skips_when_commits_reachable(tmp_path: Path) -> None:
    from _reconcile_fixtures import FakeGitHub as ReconcileFakeGitHub

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 1241)
    _advance_main_past_branch(tmp_path, remote, repo_root, branch)

    config = OrchestratorConfig()
    gh = ReconcileFakeGitHub(
        prs=[],
        issues=[_issue(1241, [config.labels.in_progress], state="OPEN")],
        repo_root=repo_root,
        pr_create_return=999,
    )

    drift = [
        DriftItem(
            kind="session_unpublished_work_salvaged",
            issue_number=1241,
            pr_number=None,
            detail="salvage",
            fix_actions=("push", "pr_create"),
            remove_labels=(config.labels.in_progress,),
            add_labels=(config.labels.pr_open,),
            branch=branch,
            base_branch="main",
        )
    ]

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"events": []}), encoding="utf-8")
    new_state = apply_fixes(
        gh, empty_state(), drift, config, repo_root=repo_root, state_path=state_path
    )

    assert not gh.prs_created
    assert (1241, config.labels.ready) not in gh.labels_added
    assert (1241, config.labels.pr_open) not in gh.labels_added

    reconcile_events = [e for e in new_state["events"] if e["kind"] == "reconcile"]
    assert any(
        e["payload"]["kind"] == "session_unpublished_work_salvaged"
        and any("salvage_skipped" in fa for fa in e["payload"]["fix_actions"])
        for e in reconcile_events
    )

    superseded_events = [
        e for e in read_event_log(state_path) if e["kind"] == "salvage_skipped_superseded"
    ]
    assert len(superseded_events) == 1
    assert superseded_events[0]["payload"]["issue_number"] == 1241
    assert superseded_events[0]["payload"]["reason"] == REASON_COMMITS_REACHABLE


def test_salvage_skip_event_kind_only_returns_registered_kinds() -> None:
    from charlie_work.salvage_superseded import (
        REASON_COMMITS_REACHABLE,
        REASON_EMPTY_DIFF,
        REASON_ISSUE_CLOSED,
        REASON_PR_MERGED,
    )

    for reason in (
        REASON_ISSUE_CLOSED,
        REASON_PR_MERGED,
        REASON_EMPTY_DIFF,
        REASON_COMMITS_REACHABLE,
        None,
        "unknown_future_reason",
    ):
        kind = salvage_skip_event_kind(reason)
        assert kind in _LEVEL_BY_KIND, (
            f"salvage_skip_event_kind({reason!r}) returned {kind!r}, which is "
            "not registered in _LEVEL_BY_KIND -- add it or narrow the mapper."
        )
