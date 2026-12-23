from __future__ import annotations

import subprocess
from pathlib import Path

from _cli_fixtures import _FakeGitHub, _make_repo
from _unescalate_fixtures import _app, _events
from charlie_work import cli
from charlie_work.claude_code import ClaudeWorkerRecord
from charlie_work.config import build_config_from_data
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    load_state,
    save_state,
    state_lock,
)
from charlie_work.command_result import CommandResult
from charlie_work.workflow import OrchestratorApp


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "init", "--initial-branch=main")
    _git(repo_root, "config", "user.email", "test@example.test")
    _git(repo_root, "config", "user.name", "test")
    _git(repo_root, "commit", "--allow-empty", "-m", "chore: seed")


def _make_branch(repo_root: Path, branch: str) -> str:
    _git(repo_root, "checkout", "-b", branch)
    (repo_root / "feat.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo_root, "add", "feat.py")
    _git(repo_root, "commit", "-m", "feat: work")
    head = _git(repo_root, "rev-parse", "HEAD").stdout.strip()
    _git(repo_root, "checkout", "main")
    return head


def _write_issue(
    issues_dir: Path,
    number: int,
    *,
    slug: str = "issue",
    title: str = "Test issue",
    state: str = "open",
    labels: tuple[str, ...] = (),
) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    labels_yaml = "[" + ", ".join(labels) + "]"
    path = issues_dir / f"{number:03d}_2026-09-17_{slug}.md"
    path.write_text(
        "---\n"
        f'title: "{title}"\n'
        f"state: {state}\n"
        f"labels: {labels_yaml}\n"
        'created: "2026-09-17"\n'
        'author: "test"\n'
        "---\n"
        "Body text.\n",
        encoding="utf-8",
    )
    return path


def _local_app(repo_root: Path, issues_dir: Path) -> OrchestratorApp:
    config = build_config_from_data(
        {
            "local_issues": {"enabled": True, "issues_dir": "docs/issues"},
            "post_mortem": {"db_path": str(repo_root / "missing-sessions.db")},
        }
    )
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    return OrchestratorApp(repo_root, paths, config, gh)


def _seed_escalated(app: OrchestratorApp, issue_number: int, *, branch: str | None) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})[str(issue_number)] = {
            "number": issue_number,
            "title": "Test issue",
            "status": "escalated",
            "escalation_reason": "session_failed_escalated",
            **({"branch_name": branch} if branch else {}),
        }
        save_state(app.paths.state_file, state)


def _label_names(gh: LocalFileGitHub, issue_number: int) -> set[str]:
    return {entry["name"] for entry in gh.issue_view(issue_number)["labels"]}


def _seed_reviewing_lane_record(
    app: OrchestratorApp,
    issues_dir: Path,
    issue_number: int,
    branch: str,
    head: str,
) -> None:
    labels = app.config.labels
    _write_issue(issues_dir, issue_number, labels=(labels.review_ready,))
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})[str(issue_number)] = {
            "number": issue_number,
            "title": "Test issue",
            "status": PASSIVE_OPEN_STATUS,
            "branch_name": branch,
        }
        save_state(app.paths.state_file, state)
    built = app._local_review_packets()
    assert built["adopted"] == [{"issue": issue_number, "branch": branch, "head": head}]
    state = load_state(app.paths.state_file)
    assert state["prs"][str(issue_number)]["status"] == "reviewing"
    assert (app.paths.prs / f"pr-{issue_number}" / "review-prompt.md").is_file()


def _escalate_lane(
    app: OrchestratorApp,
    issues_dir: Path,
    issue_number: int,
    *,
    reason: str = "max_review_dispatch_attempts_exceeded",
) -> None:
    labels = app.config.labels
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(issue_number)] = {
            **state["prs"][str(issue_number)],
            "status": "escalated",
            "escalation_reason": reason,
            "review_dispatch_attempt_count": (
                app.config.review_dispatch.max_review_dispatch_attempts
            ),
        }
        state["issues"][str(issue_number)] = {
            **state["issues"][str(issue_number)],
            "status": "escalated",
            "escalation_reason": reason,
        }
        save_state(app.paths.state_file, state)
    _write_issue(issues_dir, issue_number, labels=(labels.human_needed,))


def test_unescalate_parks_finished_local_branch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-1970-thing"
    head = _make_branch(repo_root, branch)
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 1970, labels=(labels.in_progress, labels.human_needed))
    _seed_escalated(app, 1970, branch=branch)

    result = app.unescalate(issue_number=1970)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["label_edge"] == "local_work_ready"
    assert result.data["parked_branch"] == branch

    state = load_state(app.paths.state_file)
    entry = state["issues"]["1970"]
    assert entry["status"] == PASSIVE_OPEN_STATUS
    assert entry["branch_name"] == branch
    assert "escalation_reason" not in entry

    assert _label_names(app.gh, 1970) == {labels.review_ready}

    unescalate_events = _events(state, "unescalate")
    assert len(unescalate_events) == 1
    payload = unescalate_events[0]["payload"]
    assert payload["label_edge"] == "local_work_ready"
    assert payload["parked_branch"] == branch
    assert payload["transitions"]["issue.status"] == ["escalated", PASSIVE_OPEN_STATUS]

    adopt = app._local_review_packets()
    assert adopt["adopted"] == [{"issue": 1970, "branch": branch, "head": head}]
    state = load_state(app.paths.state_file)
    record = state["prs"]["1970"]
    assert record["local"] is True
    assert record["issue_number"] == 1970
    assert record["branch"] == branch
    assert record["headRefOid"] == head
    assert "local_review_adopted" in [e["kind"] for e in state["events"]]


def test_unescalate_requeue_drops_finished_local_branch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-1970-thing"
    _make_branch(repo_root, branch)
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 1970, labels=(labels.in_progress, labels.human_needed))
    _seed_escalated(app, 1970, branch=branch)

    result = app.unescalate(issue_number=1970, requeue=True)

    assert result.ok is True
    assert result.data["changed"] is True
    assert result.data["label_edge"] == "unescalated_requeued"
    assert result.data["parked_branch"] is None

    state = load_state(app.paths.state_file)
    entry = state["issues"]["1970"]
    assert "status" not in entry

    assert _label_names(app.gh, 1970) == set()

    unescalate_events = _events(state, "unescalate")
    assert len(unescalate_events) == 1
    assert unescalate_events[0]["payload"]["label_edge"] == "unescalated_requeued"
    assert unescalate_events[0]["payload"]["parked_branch"] is None

    assert app._local_review_packets()["adopted"] == []


def test_unescalate_drops_local_branch_with_no_commits(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-7-empty"
    _git(repo_root, "branch", branch)
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 7, labels=(labels.human_needed,))
    _seed_escalated(app, 7, branch=branch)

    result = app.unescalate(issue_number=7)

    assert result.ok is True
    assert result.data["label_edge"] == "unescalated_requeued"
    assert result.data["parked_branch"] is None
    state = load_state(app.paths.state_file)
    assert "status" not in state["issues"]["7"]
    assert labels.review_ready not in _label_names(app.gh, 7)


def test_unescalate_drops_when_recorded_branch_missing(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 7, labels=(labels.human_needed,))
    _seed_escalated(app, 7, branch="agent/issue-7-gone")

    result = app.unescalate(issue_number=7)

    assert result.ok is True
    assert result.data["label_edge"] == "unescalated_requeued"
    assert result.data["parked_branch"] is None
    state = load_state(app.paths.state_file)
    assert "status" not in state["issues"]["7"]
    assert labels.review_ready not in _label_names(app.gh, 7)


def test_unescalate_drops_when_no_branch_recorded(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 7, labels=(labels.human_needed,))
    _seed_escalated(app, 7, branch=None)

    result = app.unescalate(issue_number=7)

    assert result.ok is True
    assert result.data["label_edge"] == "unescalated_requeued"
    state = load_state(app.paths.state_file)
    assert "status" not in state["issues"]["7"]
    assert labels.review_ready not in _label_names(app.gh, 7)


def test_unescalate_pr_capable_backend_still_drops(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    branch = _make_branch(tmp_path, "agent/issue-8-x")
    app = _app(tmp_path)
    _seed_escalated(app, 8, branch=branch)

    result = app.unescalate(issue_number=8)

    assert result.ok is True
    assert result.data["label_edge"] == "unescalated_requeued"
    assert result.data["parked_branch"] is None
    state = load_state(app.paths.state_file)
    assert "status" not in state["issues"]["8"]
    labels = app.config.labels
    assert (8, labels.review_ready) not in app.gh.labels_added
    assert (8, labels.human_needed) in app.gh.labels_removed


def test_unescalate_dry_run_reports_park_without_mutating(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-1970-thing"
    _make_branch(repo_root, branch)
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _write_issue(issues_dir, 1970, labels=(labels.in_progress, labels.human_needed))
    _seed_escalated(app, 1970, branch=branch)

    result = app.unescalate(issue_number=1970, dry_run=True)

    assert result.ok is True
    assert result.data["changed"] is False
    assert result.data["label_edge"] == "local_work_ready"
    assert result.data["parked_branch"] == branch

    state = load_state(app.paths.state_file)
    assert state["issues"]["1970"]["status"] == "escalated"
    assert _events(state, "unescalate") == []
    assert _label_names(app.gh, 1970) == {labels.in_progress, labels.human_needed}


def test_cli_unescalate_requeue_flag_reaches_app(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)
    captured: dict[str, object] = {}

    def _capture(
        self: OrchestratorApp,
        pr_number: int | None = None,
        issue_number: int | None = None,
        *,
        dry_run: bool = False,
        requeue: bool = False,
    ) -> CommandResult:
        captured.update(
            pr_number=pr_number,
            issue_number=issue_number,
            dry_run=dry_run,
            requeue=requeue,
        )
        return CommandResult(True, "ok", {})

    monkeypatch.setattr(OrchestratorApp, "unescalate", _capture)

    rc = cli.main(["--repo", str(repo), "unescalate", "--issue", "7", "--requeue"])

    assert rc == 0
    assert captured == {
        "pr_number": None,
        "issue_number": 7,
        "dry_run": False,
        "requeue": True,
    }

    captured.clear()
    rc = cli.main(["--repo", str(repo), "unescalate", "--issue", "7"])

    assert rc == 0
    assert captured["requeue"] is False


def test_unescalate_park_rearms_existing_lane_record(tmp_path: Path, monkeypatch) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-1970-thing"
    head = _make_branch(repo_root, branch)
    app = _local_app(repo_root, issues_dir)
    labels = app.config.labels
    _seed_reviewing_lane_record(app, issues_dir, 1970, branch, head)
    _escalate_lane(app, issues_dir, 1970)

    result = app.unescalate(issue_number=1970)

    assert result.ok is True
    assert result.data["label_edge"] == "local_work_ready"
    assert result.data["parked_branch"] == branch

    state = load_state(app.paths.state_file)
    record = state["prs"]["1970"]
    assert record["status"] == "local_pending"
    assert record["review_dispatch_attempt_count"] == 0
    assert "escalation_reason" not in record
    assert record["branch"] == branch
    issue_entry = state["issues"]["1970"]
    assert issue_entry["status"] == PASSIVE_OPEN_STATUS
    assert _label_names(app.gh, 1970) == {labels.review_ready}
    transitions = _events(state, "unescalate")[0]["payload"]["transitions"]
    assert transitions["pr.status"] == ["escalated", "local_pending"]

    rebuilt = app._local_review_packets()
    assert rebuilt["adopted"] == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["1970"]["status"] == "reviewing"

    def _fake_launch(*args, **kwargs) -> ClaudeWorkerRecord:
        return ClaudeWorkerRecord(
            issue_number=1970,
            branch=branch,
            worktree_path="/fake/wt",
            prompt_path="/fake/prompt.md",
            command=("claude", "-p"),
            pid=4242,
            started_at="2026-09-29T00:00:00Z",
            log_path="/fake/log.log",
            error=None,
            process_start_time=1.0,
        )

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", _fake_launch)
    dispatched = app._local_dispatch_reviewers()
    assert dispatched["claimed"] == [1970]
    assert dispatched["launched"][0]["pr"] == 1970


def test_unescalate_park_voids_still_valid_terminal_verdict(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-1970-thing"
    head = _make_branch(repo_root, branch)
    app = _local_app(repo_root, issues_dir)
    _seed_reviewing_lane_record(app, issues_dir, 1970, branch, head)
    verdict = app.record_local_review(
        1970,
        "request_changes",
        summary="Add coverage for the new path.",
        reviewed_head=head,
        verdict_provenance="fresh_llm_review",
    )
    assert verdict.ok, verdict.message
    _escalate_lane(app, issues_dir, 1970)

    result = app.unescalate(issue_number=1970)

    assert result.ok is True
    assert result.data["parked_branch"] == branch
    assert result.data["verdict_voided"] is True
    state = load_state(app.paths.state_file)
    assert state["prs"]["1970"]["status"] == "local_pending"
    decision = app._review_decision(1970)
    assert decision["decision"] == "pending"
    assert decision["reviewed_head_sha"] == head
    assert (app.paths.prs / "pr-1970" / "rounds").is_dir()

    rebuilt = app._local_review_packets()
    assert rebuilt["adopted"] == []
    state = load_state(app.paths.state_file)
    assert state["prs"]["1970"]["status"] == "reviewing"


def test_unescalate_park_restores_valid_approval_to_merge_lane(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    branch = "agent/issue-1970-thing"
    head = _make_branch(repo_root, branch)
    app = _local_app(repo_root, issues_dir)
    _seed_reviewing_lane_record(app, issues_dir, 1970, branch, head)
    verdict = app.record_local_review(
        1970,
        "approved",
        reviewed_head=head,
        verdict_provenance="fresh_llm_review",
    )
    assert verdict.ok, verdict.message
    _escalate_lane(app, issues_dir, 1970)

    result = app.unescalate(issue_number=1970)

    assert result.ok is True
    assert result.data["parked_branch"] == branch
    assert result.data["verdict_voided"] is False
    state = load_state(app.paths.state_file)
    record = state["prs"]["1970"]
    assert record["status"] == "approved"
    assert record["review_dispatch_attempt_count"] == 0
    assert "escalation_reason" not in record
    decision = app._review_decision(1970)
    assert decision["decision"] == "approved"
    assert decision["reviewed_head_sha"] == head
