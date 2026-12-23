from __future__ import annotations

import subprocess
from pathlib import Path

from _fake_transport import FakeAdapter, failure, make_github, ok
from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig, RuntimeConfig
from charlie_work.github_capabilities.pr_diff_fallback import (
    base_ref_from_rest_pr,
)
from charlie_work.github_transport import FailureKind
from charlie_work.instrumentation import read_event_log
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

_TOO_LARGE_BODY = {
    "message": (
        "Sorry, the diff exceeded the maximum number of files (300). "
        "Consider using 'List pull requests files' API or locally cloning "
        "the repository instead."
    ),
    "errors": [{"resource": "PullRequest", "field": "diff", "code": "too_large"}],
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.email=worker@example.test",
        "-c",
        "user.name=Worker",
        "commit",
        "-m",
        message,
    )


def _repo_with_pr_head(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _commit(repo, "base")
    _git(repo, "push", "-u", "origin", "main")
    (repo / "b.txt").write_text("new line\n", encoding="utf-8")
    _commit(repo, "pr head")
    _git(repo, "push", "origin", "HEAD:refs/pull/7/head")
    return repo


def _unavailable_event(state_file: Path) -> list[dict]:
    return [
        e for e in read_event_log(state_file) if e.get("kind") == "review_packet_diff_unavailable"
    ]


def test_base_ref_from_rest_pr_tolerates_non_pr_payloads() -> None:
    assert base_ref_from_rest_pr({"base": {"ref": "main"}}) == "main"
    assert base_ref_from_rest_pr({"base": {}}) is None
    assert base_ref_from_rest_pr({"base": {"ref": "  "}}) is None
    assert base_ref_from_rest_pr(None) is None
    assert base_ref_from_rest_pr([1, 2]) is None
    assert base_ref_from_rest_pr({"base": {"ref": "main..HEAD"}}) is None
    assert base_ref_from_rest_pr({"base": {"ref": "--flag"}}) is None


def test_pr_diff_too_large_served_from_local_git_fallback(tmp_path: Path) -> None:
    repo = _repo_with_pr_head(tmp_path)
    http = FakeAdapter(
        "http",
        [
            ok(_TOO_LARGE_BODY, status=403),
            ok({"base": {"ref": "main"}, "number": 7}),
        ],
    )
    github, http_adapter, _ = make_github(repo, http=http)

    result = github.pr_diff(7)

    assert result is not None
    assert "diff --git" in result
    assert "new line" in result
    assert len(http_adapter.api_requests) == 2
    rt = RuntimeConfig()
    state_file = runtime_paths(repo, rt.state_dir).state_file
    assert _unavailable_event(state_file) == []


def test_pr_diff_unavailable_returns_none_and_emits_warning(tmp_path: Path) -> None:
    repo = _repo_with_pr_head(tmp_path)
    http = FakeAdapter(
        "http",
        [
            ok(_TOO_LARGE_BODY, status=403),
            failure(FailureKind.ADAPTER_DEFECT, "malformed body"),
        ],
    )
    gh_alias = FakeAdapter(
        "gh",
        [failure(FailureKind.ADAPTER_DEFECT, "malformed body")],
        token="tok-1",
    )
    github, http_adapter, _ = make_github(repo, http=http, gh=gh_alias)

    result = github.pr_diff(7)

    assert result is None
    assert len([r for r in http_adapter.api_requests]) == 2
    rt = RuntimeConfig()
    state_file = runtime_paths(repo, rt.state_dir).state_file
    events = _unavailable_event(state_file)
    assert len(events) == 1
    error = events[0]["payload"]["error"]
    assert "exceeded the maximum number of files (300)" in error
    assert events[0]["payload"]["pr_number"] == 7


def test_pr_diff_empty_success_keeps_empty_string(tmp_path: Path) -> None:
    github, _, _ = make_github(tmp_path, http=FakeAdapter("http", [ok("")]))
    result = github.pr_diff(9)
    assert result == ""
    state_file = runtime_paths(tmp_path, RuntimeConfig().state_dir).state_file
    assert _unavailable_event(state_file) == []


def test_review_refuses_to_build_packet_when_diff_unavailable(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "state.json").write_text(
        '{"version": 1, "issues": {}, "prs": {}, "events": []}', encoding="utf-8"
    )
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = None
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.review(456)

    assert result.ok is False
    assert "diff unavailable" in result.message
    pr_dir = paths.prs / "pr-456"
    assert pr_dir.exists() is False
    assert fake_gh.labels_added == []
    assert result.data.get("reason") == "diff_unavailable"


def test_route_rework_candidate_does_not_flip_when_diff_unavailable(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    fake_gh = FakeGitHub(repo_root=tmp_path)
    fake_gh.diffs[456] = None
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"] = {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "status": "rework_requested",
        }
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "decision": "request_changes",
            "reviewed_head_sha": "sha-abc123",
        }
        save_state(paths.state_file, state)

    routed, review_result = app._route_rework_candidate_to_review(123, 456, "sha-abc123")

    assert review_result.ok is False
    assert review_result.data.get("reason") == "diff_unavailable"
    assert routed is False
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["status"] == "rework_requested"
    pushed = [e for e in state.get("events", []) if e.get("kind") == "rework_already_pushed"]
    assert len(pushed) == 1
    assert pushed[0]["payload"]["routed"] is False
    assert (paths.prs / "pr-456").exists() is False
    assert fake_gh.labels_added == []
