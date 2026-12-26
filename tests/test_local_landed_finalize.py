from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from charlie_work.labels import transition
from charlie_work.local_lane import branch_diff, branch_head_sha, worktree_for_branch
from charlie_work.process_utils import is_pid_alive
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (  # noqa: E402
    SLEEP_SUITE,
    _adopt_and_approve,
    _commit_file,
    _event_kinds,
    _git,
    _init_repo,
    _kill_claimed_gate,
    _lane_app,
    _lane_config,
    _make_branch,
    _no_windows_child_enumeration,  # noqa: F401 -- registers the kill-stub autouse fixture
    _seed_dead_claim,
    _wait_pid_dead,
    _write_issue,
)

from charlie_work.orchestration.local_merge_gate import (  # noqa: E402
    LOCAL_GATE_ABORT_STREAK_LIMIT,
)

BRANCH = "agent/issue-7-x"
BRANCH_8 = "agent/issue-8-y"


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-landed-"))


def _landed_sync_merge(repo: Path, branch: str) -> str:
    _git(repo, "checkout", branch)
    _git(repo, "merge", "--no-ff", "main", "-m", "merge: sync main")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "main")
    return head


def _set_record_status(app: OrchestratorApp, pr_number: int, status: str) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)]["status"] = status
        save_state(app.paths.state_file, state)


def test_landed_approved_record_finalizes_and_kills_inflight_suite(
    lane_repo: Path,
) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(
        lane_repo,
        issues_dir,
        config=_lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE}),
    )
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)

    launched = app._local_merge_approved()
    assert launched[0]["outcome"] == "suite_launched"
    claimed_pid = int(load_state_locked(app.paths.state_file)["prs"]["7"]["local_suite_pid"])
    assert is_pid_alive(claimed_pid)

    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    gate_wt = worktree_for_branch(lane_repo, BRANCH)
    assert gate_wt is not None
    _git(gate_wt, "merge", "--no-ff", "main", "-m", "merge: sync main")
    assert branch_diff(lane_repo, "main", BRANCH) == ""

    marker = len(_event_kinds(app))
    outcome = app._local_review_packets()

    assert outcome["packets"] == []
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "merged"
    assert not record.get("local_suite_pid")
    _wait_pid_dead(claimed_pid)
    new_kinds = _event_kinds(app)[marker:]
    assert "local_review_skipped_landed" in new_kinds
    assert "merge_succeeded" in new_kinds
    assert "review_packet" not in new_kinds
    issue = app.gh.issue_view(7)
    assert issue["state"] == "CLOSED"
    assert {label["name"] for label in issue["labels"]} == {app.config.labels.done}


def test_landed_pending_record_finalizes_without_review(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    assert branch_diff(lane_repo, "main", BRANCH) == ""
    app = _lane_app(lane_repo, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 7, labels=(labels.ready, labels.in_progress))
    transition(app.gh, labels, 7, "local_work_ready", state_path=app.paths.state_file)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})["7"] = {
            "number": 7,
            "title": "Test issue",
            "status": "dispatched",
            "branch_name": BRANCH,
        }
        save_state(app.paths.state_file, state)

    outcome = app._local_review_packets()

    assert outcome["packets"] == []
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "merged"
    kinds = _event_kinds(app)
    assert "local_review_skipped_landed" in kinds
    assert "merge_succeeded" in kinds
    assert "review_packet" not in kinds
    issue = app.gh.issue_view(7)
    assert issue["state"] == "CLOSED"
    assert {label["name"] for label in issue["labels"]} == {labels.done}


def test_closed_issue_landed_branch_converges_once(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    labels = app.config.labels
    _write_issue(issues_dir, 7, state="closed", labels=(labels.pr_open, labels.reviewing))

    app._local_review_packets()

    issue = app.gh.issue_view(7)
    assert issue["state"] == "CLOSED"
    assert {label["name"] for label in issue["labels"]} == {labels.done}
    assert load_state_locked(app.paths.state_file)["prs"]["7"]["status"] == "merged"

    marker = len(_event_kinds(app))
    second = app._local_review_packets()
    assert second["packets"] == []
    assert _event_kinds(app)[marker:] == []


def test_closed_issue_unprovable_diff_is_skipped_not_rebuilt(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    labels = app.config.labels
    _write_issue(issues_dir, 7, state="closed", labels=(labels.pr_open, labels.reviewing))
    _set_record_status(app, 7, "reviewing")
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["7"]["baseRefName"] = "no-such-base-ref"
        save_state(app.paths.state_file, state)
    _git(lane_repo, "checkout", BRANCH)
    _commit_file(lane_repo, "b.py", "b = 1\n", "feat: more work")
    _git(lane_repo, "checkout", "main")

    marker = len(_event_kinds(app))
    outcome = app._local_review_packets()

    assert outcome["packets"] == []
    assert {e["reason"] for e in outcome["skipped"]} == {"issue_closed"}
    new_kinds = _event_kinds(app)[marker:]
    assert "local_review_skipped_issue_closed" in new_kinds
    assert "review_packet" not in new_kinds
    issue = app.gh.issue_view(7)
    assert {label["name"] for label in issue["labels"]} == {
        labels.pr_open,
        labels.reviewing,
    }
    assert load_state_locked(app.paths.state_file)["prs"]["7"]["status"] == "reviewing"


def test_closed_issue_with_real_diff_still_surfaces(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _set_record_status(app, 7, "reviewing")
    labels = app.config.labels
    _write_issue(issues_dir, 7, state="closed", labels=(labels.pr_open, labels.reviewing))
    _git(lane_repo, "checkout", BRANCH)
    _commit_file(lane_repo, "b.py", "b = 1\n", "feat: more work")
    _git(lane_repo, "checkout", "main")
    assert branch_diff(lane_repo, "main", BRANCH)

    outcome = app._local_review_packets()

    assert [p["issue"] for p in outcome["packets"]] == [7]


def test_merge_walk_landed_edge_finalizes_without_suite(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    assert branch_diff(lane_repo, "main", BRANCH) == ""

    results = app._local_merge_approved()

    assert results[0]["outcome"] in ("merged", "already_merged")
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "merged"
    assert "local_suite_launched" not in _event_kinds(app)
    assert "local_review_skipped_landed" in _event_kinds(app)


def test_landed_record_does_not_starve_a_real_record(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head7 = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    head8 = _make_branch(lane_repo, BRANCH_8, "b.py", "b = 1\n")
    app = _lane_app(
        lane_repo,
        issues_dir,
        config=_lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE}),
    )
    try:
        _adopt_and_approve(app, issues_dir, 7, BRANCH, head7)
        _adopt_and_approve(app, issues_dir, 8, BRANCH_8, head8)
        _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
        _landed_sync_merge(lane_repo, BRANCH)

        results = app._local_merge_approved()

        by_pr = {entry["pr"]: entry for entry in results}
        assert by_pr[7]["outcome"] in ("merged", "already_merged")
        assert by_pr[8]["outcome"] == "suite_launched"
        record8 = load_state_locked(app.paths.state_file)["prs"]["8"]
        assert is_pid_alive(int(record8["local_suite_pid"]))
    finally:
        _kill_claimed_gate(app, 8)


def test_repeated_abort_with_unchanged_patch_id_escalates(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)

    for _ in range(LOCAL_GATE_ABORT_STREAK_LIMIT):
        _seed_dead_claim(app, lane_repo, 7, head)
        _set_record_status(app, 7, "reviewing")
        entry = app._local_merge_approved()[0]

    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert entry["outcome"] == "error"
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "local_gate_abort_streak_exceeded"
    issue = app.gh.issue_view(7)
    assert {label["name"] for label in issue["labels"]} == {
        app.config.labels.operator_queue,
        app.config.labels.ready,
    }


def test_abort_streak_resets_when_patch_id_changes(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)

    for _ in range(LOCAL_GATE_ABORT_STREAK_LIMIT - 1):
        _seed_dead_claim(app, lane_repo, 7, head)
        _set_record_status(app, 7, "reviewing")
        assert app._local_merge_approved()[0]["outcome"] == "gate_aborted"

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["7"]["reviewed_patch_id"] = "patch-id-of-new-content"
        save_state(app.paths.state_file, state)
    _seed_dead_claim(app, lane_repo, 7, head)
    _set_record_status(app, 7, "reviewing")
    entry = app._local_merge_approved()[0]

    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert entry["outcome"] == "gate_aborted"
    assert record["local_gate_abort_streak"] == 1
    assert record["status"] == "reviewing"


def test_landed_record_with_auto_merge_disabled_is_left_untouched(
    lane_repo: Path,
) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(
        lane_repo,
        issues_dir,
        config=_lane_config(lane_repo, issues_dir, auto_merge={"enabled": False}),
    )
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    labels_before = {label["name"] for label in app.gh.issue_view(7)["labels"]}
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    assert branch_diff(lane_repo, "main", BRANCH) == ""
    main_before = branch_head_sha(lane_repo, "main")

    outcome = app._local_review_packets()

    assert outcome["packets"] == []
    assert {e["reason"] for e in outcome["skipped"]} == {"landed_auto_merge_off"}
    marker = len(_event_kinds(app))
    second = app._local_review_packets()
    assert second["packets"] == []
    assert {e["reason"] for e in second["skipped"]} == {"landed_auto_merge_off"}
    assert len(_event_kinds(app)) == marker
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "approved"
    assert branch_head_sha(lane_repo, "main") == main_before
    issue = app.gh.issue_view(7)
    assert issue["state"] == "OPEN"
    assert {label["name"] for label in issue["labels"]} == labels_before


def test_packet_phase_landed_deferral_does_not_repeat_landed_event(
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    assert branch_diff(lane_repo, "main", BRANCH) == ""
    main_before = branch_head_sha(lane_repo, "main")

    from charlie_work.local_lane import LocalMergeOutcome
    from charlie_work.orchestration import local_gate_finalize

    outcomes: list[tuple[str, str]] = [
        ("deferred", "ff-only refused"),
        ("deferred", "ff-only refused"),
        ("merged", ""),
    ]

    def scripted_merge(
        _repo_root: Path, _base: str, _branch: str, **_kwargs: Path
    ) -> LocalMergeOutcome:
        status, detail = outcomes.pop(0)
        return LocalMergeOutcome(
            status=status,
            fast_forward=False,
            merged_sha=head if status == "merged" else None,
            detail=detail,
        )

    monkeypatch.setattr(local_gate_finalize, "merge_branch_into_base", scripted_merge)

    first = app._local_review_packets()

    assert first["packets"] == []
    assert first["skipped"] == [{"issue": 7, "reason": "landed", "outcome": "deferred"}]
    events = load_state_locked(app.paths.state_file)["events"]
    kinds = [e["kind"] for e in events]
    assert "local_review_skipped_landed" not in kinds
    deferred = [e for e in events if e["kind"] == "local_merge_deferred"]
    assert len(deferred) == 1
    assert "ff-only" in deferred[-1]["payload"]["detail"]
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "approved"
    assert branch_head_sha(lane_repo, "main") == main_before
    assert app.gh.issue_view(7)["state"] == "OPEN"

    second = app._local_review_packets()
    assert second["skipped"][0]["outcome"] == "deferred"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "approved"
    kinds = [e["kind"] for e in load_state_locked(app.paths.state_file)["events"]]
    assert "local_review_skipped_landed" not in kinds

    third = app._local_review_packets()

    assert third["skipped"][0]["outcome"] == "merged"
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "merged"
    landed = [e for e in _event_kinds(app) if e == "local_review_skipped_landed"]
    assert len(landed) == 1
    issue = app.gh.issue_view(7)
    assert issue["state"] == "CLOSED"
    assert {label["name"] for label in issue["labels"]} == {app.config.labels.done}


def test_packet_phase_landed_conflict_routes_rework_without_landed_event(
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    assert branch_diff(lane_repo, "main", BRANCH) == ""
    main_before = branch_head_sha(lane_repo, "main")

    from charlie_work.local_lane import LocalMergeOutcome
    from charlie_work.orchestration import local_gate_finalize

    def conflicted_merge(
        _repo_root: Path, _base: str, _branch: str, **_kwargs: Path
    ) -> LocalMergeOutcome:
        return LocalMergeOutcome(
            status="conflict",
            fast_forward=False,
            merged_sha=None,
            detail="staged for test",
            conflicted_paths=("a.py",),
        )

    monkeypatch.setattr(local_gate_finalize, "merge_branch_into_base", conflicted_merge)

    outcome = app._local_review_packets()

    assert outcome["packets"] == []
    assert outcome["skipped"] == [{"issue": 7, "reason": "landed", "outcome": "conflict"}]
    kinds = _event_kinds(app)
    assert "local_review_skipped_landed" not in kinds
    assert "merge_succeeded" not in kinds
    assert "merge_conflict_rework_requested" in kinds
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "rework_requested"
    assert record["local_merge_conflict_rework_attempts"] == 1
    assert branch_head_sha(lane_repo, "main") == main_before
    assert app.gh.issue_view(7)["state"] == "OPEN"


def test_packet_phase_landed_error_escalates_without_landed_event(
    lane_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)
    assert branch_diff(lane_repo, "main", BRANCH) == ""
    main_before = branch_head_sha(lane_repo, "main")

    from charlie_work.local_lane import LocalMergeOutcome
    from charlie_work.orchestration import local_gate_finalize

    def failing_merge(
        _repo_root: Path, _base: str, _branch: str, **_kwargs: Path
    ) -> LocalMergeOutcome:
        return LocalMergeOutcome(
            status="error", fast_forward=False, merged_sha=None, detail="git exploded"
        )

    monkeypatch.setattr(local_gate_finalize, "merge_branch_into_base", failing_merge)

    outcome = app._local_review_packets()

    assert outcome["packets"] == []
    assert outcome["skipped"] == [{"issue": 7, "reason": "landed", "outcome": "error"}]
    kinds = _event_kinds(app)
    assert "local_review_skipped_landed" not in kinds
    assert "merge_succeeded" not in kinds
    assert "local_merge_failed" in kinds
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["status"] == "escalated"
    assert record["escalation_reason"] == "local_merge_error"
    assert branch_head_sha(lane_repo, "main") == main_before
    issue = app.gh.issue_view(7)
    assert {label["name"] for label in issue["labels"]} == {
        app.config.labels.operator_queue,
        app.config.labels.ready,
    }


def test_finalize_resets_abort_streak(lane_repo: Path) -> None:
    issues_dir = lane_repo / "docs" / "issues"
    _init_repo(lane_repo)
    head = _make_branch(lane_repo, BRANCH, "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, BRANCH, head)
    _seed_dead_claim(app, lane_repo, 7, head)
    _set_record_status(app, 7, "reviewing")
    app._local_merge_approved()
    _set_record_status(app, 7, "approved")
    _commit_file(lane_repo, "a.py", "a = 1\n", "feat: same content landed directly")
    _landed_sync_merge(lane_repo, BRANCH)

    results = app._local_merge_approved()

    assert results[0]["outcome"] in ("merged", "already_merged")
    record = load_state_locked(app.paths.state_file)["prs"]["7"]
    assert record["local_gate_abort_streak"] == 0
    assert record["local_gate_abort_streak_patch_id"] is None
