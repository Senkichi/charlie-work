"""Characterization coverage for the dead-worker sweep's dead-session decisions.

These tests pin the sweep's write behavior for the dead-Worker cases Reconcile's
weaker copy was intended to cover. They deliberately exercise
``dead_worker_sweep.dead_sessions.classify_dead_sessions`` directly so the suite
survives deletion of the legacy Reconcile-side copy.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _dead_session_fixtures import _git, _write_dead_session_sidecar
from _dispatch_fixtures import (  # noqa: F401
    _stub_real_activity_probe_for_stalled_tests,
    _write_fleet_registry,
)
from _fakes_github import FakeGitHub
from _rework_dispatch_fixtures import _wg
from _sessions_db_fixtures import make_sessions_db
from _worktree_fixtures import (
    _init_bare_remote_and_clone,
    _setup_completed_worktree,
    _wt_scratch as _register_wt_scratch,  # noqa: F401
)
from charlie_work.config import OrchestratorConfig, PostMortemConfig
from charlie_work.dead_worker_sweep.dead_sessions import classify_dead_sessions
from charlie_work.paths import runtime_paths, resolved_layout
from charlie_work.state import empty_state, load_state, save_state
from charlie_work.worktree import create_worktree

ISSUE_NUMBER = 42
BRANCH = "agent/issue-42-x"
RATE_LIMIT_LOG = (
    "2026-05-10T12:00:00Z Devin CLI output\n"
    "Rate limit exceeded. Your rate limit resets in 30 minutes.\n"
)
PLAIN_EXIT_LOG = "worker output\nplain exit\n"

_ESCALATION_REMOVED_LABELS = [
    (ISSUE_NUMBER, "agent:done"),
    (ISSUE_NUMBER, "agent:human-needed"),
    (ISSUE_NUMBER, "agent:in-progress"),
    (ISSUE_NUMBER, "agent:needs-rework"),
    (ISSUE_NUMBER, "agent:pr-open"),
    (ISSUE_NUMBER, "agent:queued"),
    (ISSUE_NUMBER, "agent:review-ready"),
    (ISSUE_NUMBER, "agent:reviewing"),
]


def _issue(labels: list[str], *, title: str = "Fix search") -> dict[str, Any]:
    return {
        "number": ISSUE_NUMBER,
        "title": title,
        "url": f"https://example.test/issues/{ISSUE_NUMBER}",
        "body": "Search is broken",
        "labels": [{"name": label} for label in labels],
        "state": "OPEN",
    }


def _gh(
    config: OrchestratorConfig,
    repo_root: Path,
    *,
    labels: list[str] | None = None,
    title: str = "Fix search",
) -> FakeGitHub:
    gh = FakeGitHub(repo_root=repo_root)
    initial_labels = [config.labels.in_progress] if labels is None else labels
    gh.issues = [_issue(initial_labels, title=title)]
    gh.prs = []
    return gh


def _write_initial_state(paths: Any, issue_entry: dict[str, Any] | None = None) -> None:
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    state = empty_state()
    if issue_entry is not None:
        state["issues"][str(ISSUE_NUMBER)] = issue_entry
    save_state(paths.state_file, state)


def _write_dead_devin_worker(
    sessions_dir: Path,
    *,
    worktree_path: Path,
    log_text: str,
) -> Path:
    _write_dead_session_sidecar(sessions_dir, ISSUE_NUMBER, BRANCH, worktree_path)
    log_path = sessions_dir / f"issue-{ISSUE_NUMBER}.log"
    log_path.write_text(log_text, encoding="utf-8")
    return sessions_dir / f"issue-{ISSUE_NUMBER}.json"


def _run_dead_worker(
    repo_root: Path,
    config: OrchestratorConfig,
    gh: FakeGitHub,
    *,
    log_text: str,
    worktree_path: Path | None = None,
    issue_entry: dict[str, Any] | None = None,
    fleet_dir_override: Path | None = None,
) -> tuple[list[dict[str, Any]], Path, Path]:
    """Arrange the issue's state and dead devin sidecar, then run the sweep."""
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    _write_initial_state(paths, issue_entry)
    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    sidecar_path = _write_dead_devin_worker(
        sessions_dir,
        worktree_path=worktree_path or repo_root / "missing-worktree",
        log_text=log_text,
    )
    rows = classify_dead_sessions(
        sessions_dir,
        paths.state_file,
        gh,
        config,
        write_gate=_wg(paths.state_file),
        fleet_dir_override=fleet_dir_override,
    )
    return rows, sidecar_path, paths.state_file


def _repo(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    return repo_root


def _assert_dead_row(rows: list[dict[str, Any]], failure_kind: str | None) -> None:
    assert len(rows) == 1
    row = rows[0]
    assert row["issue_number"] == ISSUE_NUMBER
    assert row["adapter_kind"] == "devin"
    assert row["failure_kind"] == failure_kind
    assert row["error"] is None
    assert row["pid"] is None


def _events(state_file: Path) -> list[dict[str, Any]]:
    return load_state(state_file)["events"]


def _event_kinds(state_file: Path) -> list[str]:
    return [event["kind"] for event in _events(state_file)]


def _issue_entry(state_file: Path) -> dict[str, Any]:
    return load_state(state_file)["issues"].get(str(ISSUE_NUMBER), {})


def test_no_open_pr_throttled_death_returns_to_ready(tmp_path: Path) -> None:
    """Reconcile emits throttle bookkeeping; the sweep arms the shared throttle window before relabeling."""
    config = OrchestratorConfig()
    repo_root = _repo(tmp_path)
    gh = _gh(config, repo_root)

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root, config, gh, log_text=RATE_LIMIT_LOG
    )

    _assert_dead_row(rows, "rate_limited")
    assert not sidecar_path.exists()
    assert gh.labels_added == [(ISSUE_NUMBER, config.labels.ready)]
    assert gh.labels_removed == [(ISSUE_NUMBER, config.labels.in_progress)]
    state = load_state(state_file)
    assert state["throttled_until"]
    assert state["throttle_reason"] == "rate_limited"
    assert state["throttle_adapter_kind"] == "devin"
    assert _issue_entry(state_file)["redispatch_at"] == []
    assert _event_kinds(state_file) == ["throttle_window_set", "session_failed_relabeled"]
    throttle_event, relabel_event = _events(state_file)
    assert throttle_event["payload"]["source"] == "dead_sessions_reap"
    assert throttle_event["payload"]["reason"] == "rate_limited"
    assert relabel_event["payload"]["reason"] == "dead_worker_no_open_pr"
    assert relabel_event["payload"]["failure_kind"] == "rate_limited"


def test_no_open_pr_plain_exit_consumes_one_redispatch(tmp_path: Path) -> None:
    """Reconcile records failure bookkeeping; the sweep removes the active label, re-adds Ready, and counts one redispatch."""
    config = OrchestratorConfig()
    repo_root = _repo(tmp_path)
    gh = _gh(config, repo_root)

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root, config, gh, log_text=PLAIN_EXIT_LOG
    )

    _assert_dead_row(rows, None)
    assert not sidecar_path.exists()
    assert gh.labels_added == [(ISSUE_NUMBER, config.labels.ready)]
    assert gh.labels_removed == [(ISSUE_NUMBER, config.labels.in_progress)]
    state = load_state(state_file)
    assert state.get("throttled_until") is None
    assert "throttle_reason" not in state
    entry = _issue_entry(state_file)
    assert len(entry["redispatch_at"]) == 1
    assert _event_kinds(state_file) == ["session_failed_relabeled"]
    payload = _events(state_file)[0]["payload"]
    assert payload["reason"] == "dead_worker_no_open_pr"
    assert payload.get("failure_kind") is None
    assert payload["added_ready"] is True
    assert payload["removed_labels"] == [config.labels.in_progress]


def test_no_open_pr_redispatch_cap_escalates_to_operator_queue(tmp_path: Path) -> None:
    """Reconcile has no Restart intensity cap; the sweep escalates once the capped window would exceed the configured intensity."""
    config = OrchestratorConfig()
    repo_root = _repo(tmp_path)
    gh = _gh(config, repo_root)
    now = datetime.now(UTC)
    redispatch_at = [
        (now - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
        for minutes in (30, 20, 10)
    ]

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root,
        config,
        gh,
        log_text=PLAIN_EXIT_LOG,
        issue_entry={"number": ISSUE_NUMBER, "redispatch_at": redispatch_at},
    )

    _assert_dead_row(rows, None)
    assert not sidecar_path.exists()
    assert gh.labels_added == [(ISSUE_NUMBER, config.labels.operator_queue)]
    assert gh.labels_removed == _ESCALATION_REMOVED_LABELS
    entry = _issue_entry(state_file)
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "redispatch_cap_exceeded"
    assert entry["reason_class"] == "mechanical"
    assert len(entry["redispatch_at"]) == 4
    assert load_state(state_file).get("throttled_until") is None
    assert _event_kinds(state_file) == ["session_failed_escalated"]
    payload = _events(state_file)[0]["payload"]
    assert payload["redispatch_count"] == 4
    assert payload.get("failure_kind") is None


def test_no_open_pr_worker_blocked_escalates_mechanically(tmp_path: Path) -> None:
    """Reconcile also escalates blocked workers mechanically, but the sweep gets the verdict through its post-mortem seam first."""
    repo_root = _repo(tmp_path)
    worktree_path = repo_root / "worktree"
    now = datetime.now(UTC).isoformat()
    db_path = tmp_path / "sessions.db"
    make_sessions_db(
        db_path,
        session_id="dead-42",
        working_directory=str(worktree_path),
        created_at=now,
        rows=[
            {
                "role": "tool",
                "content": (
                    'Tool blocked: {"decision": "block", "reason": "push-gate hook rejected"}'
                ),
                "created_at": now,
            }
        ],
    )
    config = OrchestratorConfig(post_mortem=PostMortemConfig(db_path=str(db_path)))
    gh = _gh(config, repo_root)

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root,
        config,
        gh,
        log_text="some work then silence\n",
        worktree_path=worktree_path,
    )

    _assert_dead_row(rows, "worker_blocked")
    assert not sidecar_path.exists()
    assert gh.labels_added == [(ISSUE_NUMBER, config.labels.operator_queue)]
    assert gh.labels_removed == _ESCALATION_REMOVED_LABELS
    entry = _issue_entry(state_file)
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "worker_blocked"
    assert entry["reason_class"] == "mechanical"
    assert len(entry["redispatch_at"]) == 1
    assert _event_kinds(state_file) == ["session_failed_escalated"]
    payload = _events(state_file)[0]["payload"]
    assert payload["failure_kind"] == "worker_blocked"
    assert payload["redispatch_count"] == 1


def test_open_pr_throttled_death_only_arms_throttle(tmp_path: Path) -> None:
    """Reconcile has no PR-aware routing distinction here; the sweep leaves label and rework state untouched for an open PR."""
    config = OrchestratorConfig()
    repo_root = _repo(tmp_path)
    gh = _gh(config, repo_root)
    gh.prs = [
        {
            "number": 7,
            "title": "Fix #42: search",
            "url": "https://example.test/pull/7",
            "headRefName": BRANCH,
            "baseRefName": "main",
            "headRefOid": "sha-pr7",
            "body": "Closes #42",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root, config, gh, log_text=RATE_LIMIT_LOG
    )

    _assert_dead_row(rows, "rate_limited")
    assert not sidecar_path.exists()
    assert gh.labels_added == []
    assert gh.labels_removed == []
    assert _issue_entry(state_file) == {}
    state = load_state(state_file)
    assert state["throttled_until"]
    assert state["throttle_reason"] == "rate_limited"
    assert _event_kinds(state_file) == ["throttle_window_set"]
    assert _events(state_file)[0]["payload"]["source"] == "dead_sessions_reap"


def test_completed_worktree_with_commits_is_salvaged_to_pr(
    tmp_path: Path, wt_scratch: Path
) -> None:
    """Reconcile shares the salvage intent, but the sweep performs it in its dead-session lane before redispatch relabeling."""
    _remote, repo_root = _init_bare_remote_and_clone(wt_scratch / "repo")
    worktree_path, original_branch = _setup_completed_worktree(repo_root, ISSUE_NUMBER)
    if original_branch != BRANCH:
        _git(worktree_path, "branch", "-m", BRANCH)
    config = OrchestratorConfig()
    gh = _gh(config, repo_root)
    gh.pr_create_return = 101

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root,
        config,
        gh,
        log_text="some work then silence\n",
        worktree_path=worktree_path,
    )

    _assert_dead_row(rows, "unpublished_work")
    assert not sidecar_path.exists()
    assert len(gh.prs_created) == 1
    assert gh.prs_created[0]["head"] == BRANCH
    assert gh.prs_created[0]["base"] == "main"
    assert gh.labels_added == [(ISSUE_NUMBER, config.labels.pr_open)]
    assert gh.labels_removed == [(ISSUE_NUMBER, config.labels.in_progress)]
    remote_refs = _git(_remote, "for-each-ref", "--format=%(refname:short)").stdout
    assert BRANCH in remote_refs.splitlines()
    assert _issue_entry(state_file) == {}
    assert _event_kinds(state_file) == ["session_salvaged"]
    payload = _events(state_file)[0]["payload"]
    assert payload["issue_number"] == ISSUE_NUMBER
    assert payload["pr_number"] == 101


def test_cross_repo_scope_hop_escalates_without_requeue(tmp_path: Path, wt_scratch: Path) -> None:
    """Reconcile has no cross-repo scope check; the sweep overrides the dead-session kind and escalates the hop instead of requeuing."""
    config = OrchestratorConfig()
    _remote, repo_root = _init_bare_remote_and_clone(wt_scratch / "repo")
    _git(
        repo_root,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
    )
    worktree_info = create_worktree(repo_root, BRANCH, base_ref="origin/main")
    sibling_root = tmp_path / "sibling-repo-root"
    fleet_dir = tmp_path / "fleet"
    _write_fleet_registry(
        fleet_dir,
        {
            "owner/test-repo": {"repo_root": str(repo_root)},
            "owner/sibling-repo": {"repo_root": str(sibling_root)},
        },
    )
    gh = _gh(
        config,
        repo_root,
        title="sibling-repo: Migrate Y:\\fleet\\sibling-repo\\src\\sibling_repo\\worker.py to xdist_group",
    )

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root,
        config,
        gh,
        log_text=PLAIN_EXIT_LOG,
        worktree_path=worktree_info.path,
        fleet_dir_override=fleet_dir,
    )

    _assert_dead_row(rows, "stalled")
    assert not sidecar_path.exists()
    assert gh.labels_added == [(ISSUE_NUMBER, config.labels.operator_queue)]
    assert gh.labels_removed == _ESCALATION_REMOVED_LABELS
    entry = _issue_entry(state_file)
    assert entry["status"] == "escalated"
    assert entry["escalation_reason"] == "cross_repo_hop"
    assert entry["reason_class"] == "mechanical"
    assert len(entry["redispatch_at"]) == 1
    assert _event_kinds(state_file) == ["session_failed_escalated"]
    payload = _events(state_file)[0]["payload"]
    assert payload["failure_kind"] == "cross_repo_hop"
    assert payload["redispatch_count"] == 1


def test_labelless_dead_session_reaches_only_the_local_park_hook(
    tmp_path: Path, monkeypatch
) -> None:
    """Reconcile reports issue_missing_active_label drift; the sweep additionally tries the local-work Park path before leaving the issue unchanged."""
    import charlie_work.dead_worker_sweep.dead_sessions_reclaim as reclaim

    config = OrchestratorConfig()
    repo_root = _repo(tmp_path)
    gh = _gh(config, repo_root, labels=[])
    original = reclaim.park_labelless_dead_local_session
    park_calls: list[dict[str, Any]] = []

    def park_spy(**kwargs):
        park_calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(reclaim, "park_labelless_dead_local_session", park_spy)

    rows, sidecar_path, state_file = _run_dead_worker(
        repo_root, config, gh, log_text=PLAIN_EXIT_LOG
    )

    _assert_dead_row(rows, None)
    assert not sidecar_path.exists()
    assert [call["worker"].issue_number for call in park_calls] == [ISSUE_NUMBER]
    assert gh.labels_added == []
    assert gh.labels_removed == []
    assert _issue_entry(state_file) == {}
    assert _event_kinds(state_file) == []
