from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from _git_leak_guard import scrubbed_git_env
from _worktree_fixtures import _init_repo as _init_repo_templated
from charlie_work import local_suite_runner, verdict_recording
from charlie_work.atomic_write import write_json_atomic
from charlie_work.config import OrchestratorConfig, build_config_from_data
from charlie_work.labels import transition
from charlie_work.local_lane import branch_diff, branch_head_sha
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.process_utils import is_pid_alive, kill_process_tree
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = scrubbed_git_env()
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True, text=True, env=env)
    assert result.returncode == 0, (args, result.stderr)
    return result


def _init_repo(repo_root: Path) -> None:
    _init_repo_templated(repo_root)
    _git(repo_root, "config", "core.longpaths", "true")


def _write_issue(
    issues_dir: Path,
    number: int,
    *,
    state: str = "open",
    body: str = "Body.",
    labels: tuple[str, ...] = (),
) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    labels_yaml = "[" + ", ".join(labels) + "]"
    path = issues_dir / f"{number:03d}_issue.md"
    path.write_text(f"---\nstate: {state}\nlabels: {labels_yaml}\n---\n{body}\n", encoding="utf-8")
    return path


def _commit_file(repo_root: Path, relpath: str, content: str, message: str) -> str:
    path = repo_root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo_root, "add", relpath)
    _git(repo_root, "commit", "-m", message)
    return _git(repo_root, "rev-parse", "HEAD").stdout.strip()


def _make_branch(repo_root: Path, branch: str, relpath: str, content: str) -> str:
    message = f"feat: {relpath}\n".encode()
    content_bytes = content.encode()
    quoted_path = '"' + relpath.replace("\\", "\\\\").replace('"', '\\"') + '"'
    stream = b"".join(
        [
            f"commit refs/heads/{branch}\n".encode(),
            f"committer Test User <test@example.test> {int(time.time())} +0000\n".encode(),
            f"data {len(message)}\n".encode(),
            message,
            f"from refs/heads/main\nM 100644 inline {quoted_path}\n".encode(),
            f"data {len(content_bytes)}\n".encode(),
            content_bytes,
            b"\n",
        ]
    )
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo_root,
        input=stream,
        check=True,
        capture_output=True,
        env=scrubbed_git_env(),
    )
    return _git(repo_root, "rev-parse", f"refs/heads/{branch}").stdout.strip()


PASS_SUITE = 'python -c "pass"'

FAIL_SUITE = "python -c \"import sys; print('=== 1 failed, 2 passed in 0.1s ==='); sys.exit(3)\""
KILLED_SUITE = "python -c \"import sys; sys.stdout.write('....... [ 12%]'); sys.exit(1)\""

SLEEP_SUITE = 'python -c "import time; time.sleep(600)"'

UNALLOCATABLE_PID = 1 << 30


def _lane_config(repo_root: Path, issues_dir: Path, **overrides: object) -> OrchestratorConfig:
    data: dict = {
        "local_issues": {"enabled": True, "issues_dir": "docs/issues"},
        "dispatch": {"test_command": PASS_SUITE},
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


def _seed_approved(
    app: OrchestratorApp,
    issues_dir: Path,
    issue_number: int,
    branch: str,
    head: str,
) -> None:
    labels = app.config.labels
    _write_issue(issues_dir, issue_number, labels=(labels.ready, labels.pr_open))
    base_ref = "main"
    diff = branch_diff(app.repo_root, base_ref, branch)
    assert diff is not None
    content = verdict_recording.reviewed_content(diff)
    pr_dir = app.paths.prs / f"pr-{issue_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "diff.patch").write_text(diff, encoding="utf-8")
    (pr_dir / "review-prompt.md").write_text("seeded approved packet\n", encoding="utf-8")
    write_json_atomic(pr_dir / "checks.json", [])
    write_json_atomic(
        pr_dir / "pr.json",
        {
            "number": issue_number,
            "local": True,
            "title": "Test issue",
            "url": "",
            "state": "OPEN",
            "headRefName": branch,
            "headRefOid": head,
            "baseRefName": base_ref,
            "isCrossRepository": False,
            "issue_number": issue_number,
            "labels": [],
        },
    )
    reviewed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    write_json_atomic(
        pr_dir / "review-decision.json",
        {
            "carried_forward_from": [],
            "decision": "approved",
            "escalated": False,
            "issue_number": issue_number,
            "local": True,
            "pr_number": issue_number,
            "required_changes": [],
            "reviewed_at": reviewed_at,
            "reviewed_changed_files": list(content.signature.changed_files),
            "reviewed_changed_lines": list(content.signature.changed_lines),
            "reviewed_has_binary": content.signature.has_binary,
            "reviewed_head_sha": head,
            "reviewed_head_source": "packet",
            "reviewed_patch_id": content.patch_id,
            "summary": "",
            "verdict_provenance": "fresh_llm_review",
        },
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})[str(issue_number)] = {
            "number": issue_number,
            "title": "Test issue",
            "status": "approved",
            "branch_name": branch,
        }
        state.setdefault("prs", {})[str(issue_number)] = {
            "number": issue_number,
            "local": True,
            "issue_number": issue_number,
            "branch": branch,
            "headRefName": branch,
            "headRefOid": head,
            "baseRefName": base_ref,
            "title": "Test issue",
            "status": "approved",
            "decision": "approved",
            "decision_path": str(pr_dir / "review-decision.json"),
            "prompt_path": str(pr_dir / "review-prompt.md"),
            "reviewed_head_sha": head,
            "reviewed_patch_id": content.patch_id,
            "review_dispatch_status": "review_dispatch_completed",
            "review_dispatch_attempt_count": 0,
            "review_dispatch_attempt_last_head": head,
            "request_changes_count": 0,
            "review_round_kind": "first",
            "carried_forward_from": [],
        }
        save_state(app.paths.state_file, state)


def _adopt_and_approve(
    app: OrchestratorApp,
    issues_dir: Path,
    issue_number: int,
    branch: str,
    head: str,
) -> None:
    labels = app.config.labels
    _write_issue(issues_dir, issue_number, labels=(labels.ready, labels.in_progress))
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
    app._local_review_packets()
    result = app.record_local_review(
        issue_number,
        "approved",
        reviewed_head=head,
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok, result.message


def _gate_paths(app: OrchestratorApp, pr_number: int) -> local_suite_runner.SuiteGatePaths:
    return local_suite_runner.suite_gate_paths(app.paths.dispatches, pr_number)


def _wait_for_result(app: OrchestratorApp, pr_number: int, timeout_seconds: float = 90) -> dict:
    paths = _gate_paths(app, pr_number)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        result = local_suite_runner.read_gate_result(paths)
        if result is not None:
            return result
        time.sleep(0.1)
    raise AssertionError(f"suite result for pr-{pr_number} never appeared at {paths.result}")


def _wait_pid_dead(pid: int, timeout_seconds: float = 15) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if hasattr(os, "WNOHANG"):
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
        if not is_pid_alive(pid):
            return
        time.sleep(0.1)
    raise AssertionError(f"pid {pid} still alive after {timeout_seconds}s")


def _drop_claim(app: OrchestratorApp, pr_number: int) -> None:
    from charlie_work.orchestration import local_merge_gate

    _wait_pid_dead(
        int(load_state_locked(app.paths.state_file)["prs"][str(pr_number)]["local_suite_pid"])
    )
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        record = state["prs"][str(pr_number)]
        for field in local_merge_gate.LOCAL_SUITE_CLAIM_FIELDS:
            record.pop(field, None)
        save_state(app.paths.state_file, state)


def _kill_claimed_gate(app: OrchestratorApp, pr_number: int) -> int:
    state = load_state_locked(app.paths.state_file)
    record = state["prs"][str(pr_number)]
    if not record.get("local_suite_pid"):
        return 0
    pid = int(record["local_suite_pid"])
    kill_process_tree(pid, record.get("local_suite_process_start_time"))
    _wait_pid_dead(pid)
    return pid


def _gate_identity(app: OrchestratorApp, number: int) -> tuple[int, Any]:
    record = load_state_locked(app.paths.state_file)["prs"][str(number)]
    return int(record["local_suite_pid"]), record["local_suite_process_start_time"]


def _seed_dead_claim(
    app: OrchestratorApp,
    repo_root: Path,
    number: int,
    head: str,
    *,
    resync_count: int | None = None,
    orphan_count: int | None = None,
    infra_relaunch_count: int | None = None,
) -> None:
    paths = _gate_paths(app, number)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        record = state["prs"][str(number)]
        record.update(
            {
                "local_suite_pid": UNALLOCATABLE_PID,
                "local_suite_process_start_time": None,
                "local_suite_started_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "local_suite_log": str(paths.log),
                "local_suite_gate_dir": str(paths.gate_dir),
                "local_suite_head": head,
                "local_suite_base_sha": branch_head_sha(repo_root, "main"),
            }
        )
        if resync_count is not None:
            record["local_suite_resync_count"] = resync_count
        if orphan_count is not None:
            record["local_suite_orphan_count"] = orphan_count
        if infra_relaunch_count is not None:
            record["local_suite_infra_relaunch_count"] = infra_relaunch_count
        save_state(app.paths.state_file, state)


def _event_kinds(app: OrchestratorApp) -> list[str]:
    return [e["kind"] for e in load_state_locked(app.paths.state_file)["events"]]


def _events_of_kind(app: OrchestratorApp, kind: str) -> list[dict]:
    return [e for e in load_state_locked(app.paths.state_file)["events"] if e["kind"] == kind]


@pytest.fixture(autouse=True)
def _no_windows_child_enumeration(monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.process_utils as process_utils

    monkeypatch.setattr(process_utils, "_enumerate_child_pids", lambda _pid: [])


@pytest.fixture(name="moved_base_gate")
def _moved_base_gate(lane_repo: Path) -> Iterator[OrchestratorApp]:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    assert app._local_merge_approved()[0]["outcome"] == "suite_launched"
    _wait_for_result(app, 7)
    _drop_claim(app, 7)
    _commit_file(lane_repo, "other.py", "x = 1\n", "another PR merged first")
    yield app
    _kill_claimed_gate(app, 7)


@pytest.fixture(name="approved_sleep_gate")
def _approved_sleep_gate(lane_repo: Path) -> Iterator[OrchestratorApp]:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    config = _lane_config(lane_repo, issues_dir, dispatch={"test_command": SLEEP_SUITE})
    app = _lane_app(lane_repo, issues_dir, config=config)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    yield app
    _kill_claimed_gate(app, 7)
