from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from _git_leak_guard import scrubbed_git_env
from _worktree_fixtures import _init_repo as _init_repo_templated
from _local_gate_helpers import drive_merge_gate
from charlie_work.backlog_reachability import _get_open_blockers_for_issue
from charlie_work.config import OrchestratorConfig, build_config_from_data
from charlie_work.labels import transition
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_lane import (
    branch_head_sha,
    is_ancestor,
    worktree_for_branch,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


_FAILING_SUITE = (
    "python -c \"import sys; print('=== 1 failed, 2 passed in 0.12s ==='); sys.exit(1)\""
)


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = scrubbed_git_env()
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True, text=True, env=env)
    assert result.returncode == 0, (args, result.stderr)
    return result


def _init_repo(repo_root: Path) -> None:
    _init_repo_templated(repo_root)
    _git(repo_root, "config", "core.longpaths", "true")


def test_init_repo_goes_through_the_git_template(tmp_path: Path) -> None:
    import _git_templates

    before = _git_templates._REGISTRY.materialized["plain"]
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert _git_templates._REGISTRY.materialized["plain"] == before + 1
    assert _git(repo, "rev-parse", "--verify", "main").stdout.strip()


def _write_issue(
    issues_dir: Path,
    number: int,
    *,
    state: str,
    body: str = "Body.",
    labels: tuple[str, ...] = (),
) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    labels_yaml = "[" + ", ".join(labels) + "]"
    path = issues_dir / f"{number:03d}_issue.md"
    path.write_text(f"---\nstate: {state}\nlabels: {labels_yaml}\n---\n{body}\n", encoding="utf-8")
    return path


def _commit_on_branch(repo_root: Path, branch: str, filename: str) -> None:
    _git(repo_root, "switch", "-c", branch)
    (repo_root / filename).write_text("x = 1\n", encoding="utf-8")
    _git(repo_root, "add", filename)
    _git(repo_root, "commit", "-m", "work")
    _git(repo_root, "switch", "main")


@pytest.fixture
def local_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    _write_issue(issues_dir, 1, state="closed", body="Add helper.")
    _write_issue(issues_dir, 2, state="open", body="Blocked by #1\n\nUse the helper.")
    return repo_root, issues_dir


def test_closed_blocker_with_unmerged_worker_branch_still_counts_as_open(
    local_repo: tuple[Path, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    with caplog.at_level("WARNING", logger="charlie_work.local_issues"):
        assert gh.are_issues_open([1]) == {1}
        gh.are_issues_open([1])
        gh.are_issues_open([1])
    warnings = [r for r in caplog.records if "worker branch is not merged" in r.getMessage()]
    assert len(warnings) == 1

    declared, open_blockers = _get_open_blockers_for_issue(gh, gh.issue_view(2))
    assert declared == [1]
    assert open_blockers == [1]


def test_closed_blocker_merged_branch_counts_as_closed(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _git(repo_root, "merge", "--no-ff", "-m", "merge", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()
    _declared, open_blockers = _get_open_blockers_for_issue(gh, gh.issue_view(2))
    assert open_blockers == []


def test_closed_blocker_merged_then_branch_deleted_counts_as_closed(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _git(repo_root, "merge", "--no-ff", "-m", "merge", "agent/issue-1-add-helper")
    _git(repo_root, "branch", "-D", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()


def test_closed_issue_never_dispatched_falls_back_to_frontmatter(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()
    _declared, open_blockers = _get_open_blockers_for_issue(gh, gh.issue_view(2))
    assert open_blockers == []


def test_park_comment_branch_off_convention_still_blocks(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "custom/helper-branch", "helper.py")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    comment = repo_root / "comment.md"
    comment.write_text(
        "Work for this issue is committed on branch `custom/helper-branch`. "
        "This repo has no remote.",
        encoding="utf-8",
    )
    gh.issue_comment(1, comment)

    assert gh.are_issues_open([1]) == {1}


def test_park_comment_branch_deleted_after_merge_counts_as_closed(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _git(repo_root, "merge", "--no-ff", "-m", "merge", "agent/issue-1-add-helper")
    _git(repo_root, "branch", "-D", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    comment = repo_root / "comment.md"
    comment.write_text(
        "Work for this issue is committed on branch `agent/issue-1-add-helper`. "
        "This repo has no remote.",
        encoding="utf-8",
    )
    gh.issue_comment(1, comment)

    assert gh.are_issues_open([1]) == set()


def test_configured_branch_prefix_drives_the_convention_scan(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    _write_issue(issues_dir, 1, state="closed")
    _commit_on_branch(repo_root, "bot/task-1-add-helper", "helper.py")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir, branch_prefix="bot/task")

    assert gh.are_issues_open([1]) == {1}
    default_gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    assert default_gh.are_issues_open([1]) == set()


def test_sibling_issue_number_is_not_a_worker_branch(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-12-other", "helper.py")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()


def test_open_issue_is_unaffected_by_the_merge_check(local_repo: tuple[Path, Path]) -> None:
    repo_root, issues_dir = local_repo
    _write_issue(issues_dir, 3, state="open")
    _commit_on_branch(repo_root, "agent/issue-3-wip", "wip.py")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([3]) == {3}


def test_branch_pointing_at_base_counts_as_landed(local_repo: tuple[Path, Path]) -> None:
    repo_root, issues_dir = local_repo
    _git(repo_root, "branch", "agent/issue-1-empty")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()


@pytest.fixture
def lane_repo() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-merge-gate-"))


def _commit_file(repo_root: Path, relpath: str, content: str, message: str) -> str:
    path = repo_root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo_root, "add", relpath)
    _git(repo_root, "commit", "-m", message)
    return _git(repo_root, "rev-parse", "HEAD").stdout.strip()


def _make_branch(repo_root: Path, branch: str, relpath: str, content: str) -> str:
    _git(repo_root, "checkout", "-b", branch)
    head = _commit_file(repo_root, relpath, content, f"feat: {relpath}")
    _git(repo_root, "checkout", "main")
    return head


def _lane_config(repo_root: Path, issues_dir: Path, **overrides: object) -> OrchestratorConfig:
    data: dict = {
        "local_issues": {"enabled": True, "issues_dir": "docs/issues"},
        "dispatch": {"test_command": 'python -c "pass"'},
    }
    for section, values in overrides.items():
        data.setdefault(section, {}).update(values)
    return build_config_from_data(data)


def _lane_app(
    repo_root: Path,
    issues_dir: Path,
    config: OrchestratorConfig | None = None,
) -> OrchestratorApp:
    cfg = config or _lane_config(repo_root, issues_dir)
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    paths = runtime_paths(repo_root, cfg.runtime.state_dir)
    return OrchestratorApp(repo_root, paths, cfg, gh)


def _parked_lane_issue(
    app: OrchestratorApp, issues_dir: Path, issue_number: int, branch: str
) -> None:
    labels = app.config.labels
    _write_issue(issues_dir, issue_number, state="open", labels=(labels.ready, labels.in_progress))
    transition(app.gh, labels, issue_number, "local_work_ready", state_path=app.paths.state_file)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})[str(issue_number)] = {
            "number": issue_number,
            "title": "Test issue",
            "status": "dispatched",
            "branch_name": branch,
        }
        save_state(app.paths.state_file, state)


def _adopt_and_approve(
    app: OrchestratorApp, issues_dir: Path, branch: str, head: str, issue_number: int = 7
) -> None:
    _parked_lane_issue(app, issues_dir, issue_number, branch)
    app._local_review_packets()
    result = app.record_local_review(
        issue_number,
        "approved",
        reviewed_head=head,
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok, result.message


def _land_rework_and_reapprove(
    repo_root: Path,
    app: OrchestratorApp,
    issues_dir: Path,
    branch: str,
    relpath: str,
    content: str,
    issue_number: int = 7,
) -> str:
    worktree = worktree_for_branch(repo_root, branch)
    assert worktree is not None, f"no worktree registered for {branch!r}"
    head = _commit_file(worktree, relpath, content, "rework")
    app._local_review_packets()
    result = app.record_local_review(
        issue_number,
        "approved",
        reviewed_head=head,
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok, result.message
    return head


class TestLocalMergeReworkCaps:
    def test_merge_conflict_routes_to_rework_below_cap_then_escalates(
        self, lane_repo: Path
    ) -> None:
        _init_repo(lane_repo)
        issues_dir = lane_repo / "docs" / "issues"
        _commit_file(lane_repo, "shared.py", "v = 1\n", "seed shared")
        head = _make_branch(lane_repo, "agent/issue-7-x", "shared.py", "v = 2\n")
        app = _lane_app(lane_repo, issues_dir)
        _adopt_and_approve(app, issues_dir, "agent/issue-7-x", head)
        _commit_file(lane_repo, "shared.py", "v = 3\n", "conflicting base edit")

        results = app._local_merge_approved()

        assert results[0]["outcome"] == "conflict"
        assert results[0]["routed_to"] == "rework"
        state = load_state_locked(app.paths.state_file)
        pr_entry = state["prs"]["7"]
        assert pr_entry["local_merge_conflict_rework_attempts"] == 1
        assert pr_entry["status"] == "rework_requested"
        assert state["issues"]["7"]["status"] == "rework_requested"

        _land_rework_and_reapprove(
            lane_repo, app, issues_dir, "agent/issue-7-x", "rework.py", "r = 1\n"
        )
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["7"]["local_merge_conflict_rework_attempts"] == 1
        assert state["prs"]["7"]["status"] == "approved"

        results = app._local_merge_approved()

        assert results[0]["outcome"] == "conflict"
        assert results[0]["routed_to"] == "escalated"
        state = load_state_locked(app.paths.state_file)
        pr_entry = state["prs"]["7"]
        assert pr_entry["status"] == "escalated"
        assert pr_entry["escalation_reason"] == "local_merge_rework_cap_exceeded"
        assert pr_entry["local_merge_conflict_rework_attempts"] == 2
        issue_entry = state["issues"]["7"]
        assert issue_entry["status"] == "escalated"
        assert issue_entry["escalation_reason"] == "local_merge_rework_cap_exceeded"
        assert issue_entry["reason_class"] == "mechanical"
        kinds = [e["kind"] for e in state["events"]]
        assert "local_merge_rework_escalated" in kinds
        labels = {lb["name"] for lb in app.gh.issue_view(7)["labels"]}
        assert app.config.labels.operator_queue in labels
        assert not is_ancestor(lane_repo, head, branch_head_sha(lane_repo, "main"))
        assert app._local_merge_approved() == []

    def test_suite_failure_routes_to_rework_below_cap_then_escalates(
        self, lane_repo: Path
    ) -> None:
        _init_repo(lane_repo)
        issues_dir = lane_repo / "docs" / "issues"
        head = _make_branch(
            lane_repo, "agent/issue-7-x", "test_bad.py", "def test_x(): assert False\n"
        )
        config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": _FAILING_SUITE})
        app = _lane_app(lane_repo, issues_dir, config=config)
        _adopt_and_approve(app, issues_dir, "agent/issue-7-x", head)

        results = drive_merge_gate(app, 7)

        assert results[0]["outcome"] == "suite_failed"
        assert results[0]["routed_to"] == "rework"
        state = load_state_locked(app.paths.state_file)
        pr_entry = state["prs"]["7"]
        assert pr_entry["local_suite_failed_rework_attempts"] == 1
        assert pr_entry["status"] == "rework_requested"
        kinds = [e["kind"] for e in state["events"]]
        assert "local_suite_failed" in kinds
        assert pr_entry.get("local_merge_conflict_rework_attempts", 0) == 0

        _land_rework_and_reapprove(
            lane_repo, app, issues_dir, "agent/issue-7-x", "rework.py", "r = 1\n"
        )
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["7"]["local_suite_failed_rework_attempts"] == 1

        results = drive_merge_gate(app, 7)

        assert results[0]["outcome"] == "suite_failed"
        assert results[0]["routed_to"] == "escalated"
        state = load_state_locked(app.paths.state_file)
        pr_entry = state["prs"]["7"]
        assert pr_entry["status"] == "escalated"
        assert pr_entry["escalation_reason"] == "local_merge_rework_cap_exceeded"
        assert pr_entry["local_suite_failed_rework_attempts"] == 2
        issue_entry = state["issues"]["7"]
        assert issue_entry["status"] == "escalated"
        assert issue_entry["escalation_reason"] == "local_merge_rework_cap_exceeded"
        kinds = [e["kind"] for e in state["events"]]
        assert "local_merge_rework_escalated" in kinds
        labels = {lb["name"] for lb in app.gh.issue_view(7)["labels"]}
        assert app.config.labels.operator_queue in labels

    def test_counters_reset_on_successful_merge(self, lane_repo: Path) -> None:
        _init_repo(lane_repo)
        issues_dir = lane_repo / "docs" / "issues"
        _commit_file(lane_repo, "shared.py", "v = 1\n", "seed shared")
        head = _make_branch(lane_repo, "agent/issue-7-x", "shared.py", "v = 2\n")
        app = _lane_app(lane_repo, issues_dir)
        _adopt_and_approve(app, issues_dir, "agent/issue-7-x", head)
        _commit_file(lane_repo, "shared.py", "v = 3\n", "conflicting base edit")

        results = app._local_merge_approved()

        assert results[0]["outcome"] == "conflict"
        assert results[0]["routed_to"] == "rework"
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["7"]["local_merge_conflict_rework_attempts"] == 1

        worktree = worktree_for_branch(lane_repo, "agent/issue-7-x")
        assert worktree is not None
        head = _commit_file(worktree, "shared.py", "v = 3\n", "rework: resolve the conflict")
        app._local_review_packets()
        state = load_state_locked(app.paths.state_file)
        assert state["prs"]["7"]["local_merge_conflict_rework_attempts"] == 1
        result = app.record_local_review(
            7, "approved", reviewed_head=head, verdict_provenance="fresh_llm_review"
        )
        assert result.ok, result.message

        results = drive_merge_gate(app, 7)

        assert results[0]["outcome"] in ("merged", "already_merged")
        state = load_state_locked(app.paths.state_file)
        pr_entry = state["prs"]["7"]
        assert pr_entry["status"] == "merged"
        assert pr_entry["local_merge_conflict_rework_attempts"] == 0
        assert pr_entry["local_suite_failed_rework_attempts"] == 0
