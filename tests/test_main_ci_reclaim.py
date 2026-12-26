from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import charlie_work.main_ci_reclaim as main_ci_reclaim_module
from charlie_work.git_retry import RetryOutcome
from charlie_work.github import GitHubRunResult
from charlie_work.main_ci_reclaim import (
    _is_strict_ancestor,
    _object_exists,
    _origin_https_rewrite_args,
    _ssh_remote_url_to_https,
    reclaim_superseded_main_ci_runs,
)
from charlie_work.subprocess_runner import RunResult, run_captured


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_repo(repo_root: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "init", "--initial-branch=main")
    _git(repo_root, "config", "user.email", "test@example.test")
    _git(repo_root, "config", "user.name", "Test User")


def _commit(repo_root: Path, message: str) -> str:
    _git(repo_root, "commit", "--allow-empty", "-m", message)
    return _git(repo_root, "rev-parse", "HEAD").stdout.strip()


def _clone(origin: Path, repo_root: Path) -> None:
    subprocess.run(
        ["git", "clone", str(origin), str(repo_root)], check=True, capture_output=True, text=True
    )
    _git(repo_root, "config", "user.email", "test@example.test")
    _git(repo_root, "config", "user.name", "Test User")


@dataclass
class FakeGh:
    dry_run: bool = False
    tip_commits: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    tip_commit_errors: dict[str, str] = field(default_factory=dict)
    workflow_runs: list[dict[str, Any]] = field(default_factory=list)
    refetch_status_overrides: dict[int, str] = field(default_factory=dict)
    cancel_ok_overrides: dict[int, bool] = field(default_factory=dict)
    cancel_calls: list[int] = field(default_factory=list)
    list_calls: int = 0
    list_args: list[tuple[tuple[str, str], dict[str, Any]]] = field(default_factory=list)
    list_error: str | None = None
    refetch_calls: list[int] = field(default_factory=list)

    def commit(self, sha: str) -> GitHubRunResult:
        if sha in self.tip_commit_errors:
            return GitHubRunResult(
                ok=False,
                returncode=1,
                stdout="",
                stderr=self.tip_commit_errors[sha],
                value=None,
                error=self.tip_commit_errors[sha],
            )
        commit = self.tip_commits.get(sha)
        if not isinstance(commit, dict):
            return GitHubRunResult(
                ok=False,
                returncode=1,
                stdout="",
                stderr="",
                value=None,
                error=f"commit {sha} not found",
            )
        return GitHubRunResult(ok=True, returncode=0, stdout="", stderr="", value=commit)

    def workflow_runs_on_branch(
        self,
        workflow: str,
        branch: str,
        *,
        status: str | None = None,
        event: str | None = None,
        limit: int = 100,
    ) -> GitHubRunResult:
        self.list_calls += 1
        self.list_args.append(
            ((workflow, branch), {"status": status, "event": event, "limit": limit})
        )
        if self.list_error is not None:
            return GitHubRunResult(
                ok=False,
                returncode=1,
                stdout="",
                stderr=self.list_error,
                value=None,
                error=self.list_error,
            )
        rows = []
        for row in self.workflow_runs:
            translated = {}
            if "databaseId" in row or "id" in row:
                translated["databaseId"] = row.get("databaseId", row.get("id"))
            if "status" in row:
                translated["status"] = row["status"]
            if "createdAt" in row or "created_at" in row:
                translated["createdAt"] = row.get("createdAt", row.get("created_at"))
            if "headSha" in row or "head_sha" in row:
                translated["headSha"] = row.get("headSha", row.get("head_sha"))
            rows.append(translated)
        return GitHubRunResult(ok=True, returncode=0, stdout="", stderr="", value=rows)

    def workflow_run(self, run_id: int) -> dict[str, Any] | None:
        self.refetch_calls.append(run_id)
        status = self.refetch_status_overrides.get(run_id)
        if status is None:
            status = next(
                (
                    r["status"]
                    for r in self.workflow_runs
                    if r.get("id", r.get("databaseId")) == run_id
                ),
                "queued",
            )
        return {"status": status}

    def workflow_run_command(self, run_id: int, command: str) -> GitHubRunResult:
        assert command == "cancel"
        self.cancel_calls.append(run_id)
        ok = self.cancel_ok_overrides.get(run_id, True)
        return GitHubRunResult(
            ok=ok,
            returncode=0 if ok else 1,
            stdout="",
            stderr="",
            error=None if ok else "cancel failed",
        )


@pytest.fixture
def repo_with_history(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    origin = tmp_path / "origin"
    _init_repo(origin)
    c1 = _commit(origin, "c1")
    c2 = _commit(origin, "c2")
    c3 = _commit(origin, "c3")
    _git(origin, "checkout", "-b", "feature")
    d1 = _commit(origin, "d1 (divergent)")
    _git(origin, "checkout", "main")

    repo_root = tmp_path / "repo"
    _clone(origin, repo_root)
    return repo_root, c1, c2, c3, d1


def test_object_exists_true_for_known_false_for_unknown(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, _c3, _d1 = repo_with_history
    assert _object_exists(repo_root, c1) is True
    assert _object_exists(repo_root, "0" * 40) is False


def test_is_strict_ancestor_true_for_real_ancestor(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    assert _is_strict_ancestor(repo_root, c1, c3) is True


def test_is_strict_ancestor_false_for_equal_shas(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, _d1 = repo_with_history
    assert _is_strict_ancestor(repo_root, c3, c3) is False


def test_is_strict_ancestor_false_for_divergent_branch(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, d1 = repo_with_history
    assert _is_strict_ancestor(repo_root, d1, c3) is False


def test_is_strict_ancestor_false_for_unfetched_object(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    _init_repo(origin)
    c1 = _commit(origin, "c1")
    c2 = _commit(origin, "c2")
    repo_root = tmp_path / "repo"
    _clone(origin, repo_root)

    unrelated = tmp_path / "unrelated"
    _init_repo(unrelated)
    stray = _commit(unrelated, "never pushed anywhere repo_root can see")

    assert _is_strict_ancestor(repo_root, stray, c2) is False
    assert _is_strict_ancestor(repo_root, c1, stray) is False


def test_is_strict_ancestor_asks_git_once(
    repo_with_history: tuple[Path, str, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    calls: list[list[str]] = []

    def recording_run_captured(command: list[str], *args: Any, **kwargs: Any) -> RunResult:
        calls.append(list(command))
        return run_captured(command, *args, **kwargs)

    monkeypatch.setattr(main_ci_reclaim_module, "run_captured", recording_run_captured)

    assert _is_strict_ancestor(repo_root, c1, c3) is True
    assert calls == [["git", "merge-base", "--is-ancestor", c1, c3]]


def test_reclaim_cancels_strict_ancestor_queued_run(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 111, "head_sha": c1, "status": "queued", "created_at": "t1"},
        ],
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert result.tip_sha == c3
    assert [r.run_id for r in result.cancelled] == [111]
    assert gh.cancel_calls == [111]
    assert gh.refetch_calls == [111]


def test_reclaim_reads_gh_dialect_run_keys(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"databaseId": 111, "headSha": c1, "status": "queued", "createdAt": "t1"},
            {"databaseId": 222, "headSha": c3, "status": "queued", "createdAt": "t2"},
        ],
    )

    result = reclaim_superseded_main_ci_runs(gh, repo_root)

    assert result.ok is True
    assert len(result.cancelled) == 1
    assert result.cancelled[0].run_id == 111
    assert result.cancelled[0].head_sha == c1
    assert result.cancelled[0].created_at == "t1"
    assert gh.cancel_calls == [111]
    assert gh.refetch_calls == [111]


def test_reclaim_lists_push_runs_on_the_default_branch_through_workflow_runs_on_branch(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(tip_commits={"main": {"sha": c3}})

    result = reclaim_superseded_main_ci_runs(gh, repo_root)

    assert result.ok is True
    assert gh.list_args == [(("ci.yml", "main"), {"status": None, "event": "push", "limit": 30})]


def test_reclaim_list_failure_is_reported(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(tip_commits={"main": {"sha": c3}}, list_error="boom")

    result = reclaim_superseded_main_ci_runs(gh, repo_root)

    assert result.ok is False
    assert result.error == "failed to list workflow runs: boom"
    assert gh.cancel_calls == []


def test_reclaim_never_cancels_main_tip_run(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 222, "head_sha": c3, "status": "queued", "created_at": "t1"},
        ],
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert result.cancelled == ()
    assert gh.cancel_calls == []
    assert gh.refetch_calls == []


def test_reclaim_never_cancels_run_already_started(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 333, "head_sha": c1, "status": "in_progress", "created_at": "t1"},
        ],
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert result.cancelled == ()
    assert gh.cancel_calls == []


def test_reclaim_never_cancels_run_that_started_between_list_and_cancel(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 444, "head_sha": c1, "status": "queued", "created_at": "t1"},
        ],
        refetch_status_overrides={444: "in_progress"},
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert result.cancelled == ()
    assert result.skipped_started_before_cancel == 1
    assert gh.cancel_calls == []
    assert gh.refetch_calls == [444]


def test_reclaim_skips_non_ancestor_candidate(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 555, "head_sha": d1, "status": "queued", "created_at": "t1"},
        ],
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert result.cancelled == ()
    assert result.skipped_not_ancestor == 1
    assert gh.cancel_calls == []
    assert gh.refetch_calls == []


def test_reclaim_fails_safe_when_fetch_fails(tmp_path: Path) -> None:
    repo_root = tmp_path / "lonely-repo"
    _init_repo(repo_root)
    _commit(repo_root, "only commit")
    gh = FakeGh()
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is False
    assert result.error is not None and "fetch" in result.error
    assert gh.list_calls == 0
    assert gh.cancel_calls == []
    assert result.fetch_attempts == 1


def test_reclaim_fetch_attempts_defaults_to_one_without_retry(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(tip_commits={"main": {"sha": c3}})
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert result.fetch_attempts == 1


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:owner/repo.git", "https://github.com/owner/repo.git"),
        ("git@github.com:owner/repo", "https://github.com/owner/repo"),
        ("github.com:owner/repo.git", "https://github.com/owner/repo.git"),
        ("git@ghe.corp.internal:owner/repo.git", "https://ghe.corp.internal/owner/repo.git"),
        ("ssh://git@github.com/owner/repo.git", "https://github.com/owner/repo.git"),
        ("ssh://git@github.com:2222/owner/repo.git", "https://github.com/owner/repo.git"),
        ("ssh://github.com/owner/repo.git", "https://github.com/owner/repo.git"),
        ("https://github.com/owner/repo.git", None),
        ("http://github.com/owner/repo.git", None),
        ("git://github.com/owner/repo.git", None),
        ("file:///srv/repos/repo.git", None),
        ("/srv/repos/repo", None),
        ("C:\\srv\\repos\\repo", None),
        ("git@myhost:owner/repo.git", None),
        ("myhost:owner/repo.git", None),
        ("git@github.com:", None),
        ("ssh://git@github.com/", None),
        ("ssh://git@github.com", None),
        ("", None),
    ],
)
def test_ssh_remote_url_to_https(url: str, expected: str | None) -> None:
    assert _ssh_remote_url_to_https(url) == expected


def test_origin_https_rewrite_args_rewrites_ssh_origin(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    _git(repo_root, "remote", "add", "origin", "git@github.com:owner/repo.git")
    assert _origin_https_rewrite_args(repo_root) == [
        "-c",
        "url.https://github.com/owner/repo.git.insteadOf=git@github.com:owner/repo.git",
    ]


def test_origin_https_rewrite_args_leaves_https_origin_alone(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    _git(repo_root, "remote", "add", "origin", "https://github.com/owner/repo.git")
    assert _origin_https_rewrite_args(repo_root) == []


def test_origin_https_rewrite_args_no_origin(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    assert _origin_https_rewrite_args(repo_root) == []


def test_origin_https_rewrite_args_local_path_origin(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, _c3, _d1 = repo_with_history
    assert _origin_https_rewrite_args(repo_root) == []


def test_reclaim_fetch_rewrites_ssh_origin_to_https(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    tip_sha = _commit(repo_root, "tip")
    _git(repo_root, "remote", "add", "origin", "git@github.com:owner/repo.git")

    calls: list[list[str]] = []

    def fake_run_git_with_retry(
        command: list[str], *, cwd: Path, timeout_seconds: int, **_kwargs: Any
    ) -> RunResult:
        calls.append(command)
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(main_ci_reclaim_module, "run_git_with_retry", fake_run_git_with_retry)
    gh = FakeGh(tip_commits={"main": {"sha": tip_sha}})
    result = reclaim_superseded_main_ci_runs(gh, repo_root)

    assert result.ok is True
    assert calls == [
        [
            "git",
            "-c",
            "url.https://github.com/owner/repo.git.insteadOf=git@github.com:owner/repo.git",
            "fetch",
            "origin",
            "main",
        ]
    ]


def test_reclaim_fetch_disables_terminal_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    tip_sha = _commit(repo_root, "tip")

    seen_run_command: list[Any] = []

    def fake_run_git_with_retry(
        command: list[str], *, cwd: Path, timeout_seconds: int, **kwargs: Any
    ) -> RunResult:
        seen_run_command.append(kwargs.get("run_command"))
        return RunResult(returncode=0, stdout="", stderr="", error=None)

    monkeypatch.setattr(main_ci_reclaim_module, "run_git_with_retry", fake_run_git_with_retry)
    gh = FakeGh(tip_commits={"main": {"sha": tip_sha}})
    result = reclaim_superseded_main_ci_runs(gh, repo_root)

    assert result.ok is True
    assert len(seen_run_command) == 1
    run_command = seen_run_command[0]
    assert run_command is not None
    assert run_command.func is run_captured
    assert run_command.keywords == {"extra_env": {"GIT_TERMINAL_PROMPT": "0"}}


def test_reclaim_wires_fetch_through_run_git_with_retry(
    monkeypatch: pytest.MonkeyPatch,
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, c3, _d1 = repo_with_history
    calls: list[dict[str, Any]] = []

    def fake_run_git_with_retry(
        command: list[str], *, cwd: Path, timeout_seconds: int, on_retry=None, **_kwargs: Any
    ):
        calls.append({"command": command, "cwd": cwd, "timeout_seconds": timeout_seconds})
        result = run_captured(command, cwd=cwd, timeout_seconds=timeout_seconds)
        if on_retry is not None:
            on_retry(RetryOutcome(attempts=2, ok=result.ok, error=result.error))
        return result

    monkeypatch.setattr(main_ci_reclaim_module, "run_git_with_retry", fake_run_git_with_retry)
    gh = FakeGh(tip_commits={"main": {"sha": c3}})
    result = reclaim_superseded_main_ci_runs(gh, repo_root)

    assert len(calls) == 1
    assert calls[0]["command"] == ["git", "fetch", "origin", "main"]
    assert calls[0]["cwd"] == repo_root
    assert result.ok is True
    assert result.fetch_attempts == 2


def test_reclaim_fails_safe_when_tip_resolution_fails(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, _c3, _d1 = repo_with_history
    gh = FakeGh(tip_commits={})
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is False
    assert result.error is not None and "tip" in result.error
    assert gh.list_calls == 0
    assert gh.cancel_calls == []


def test_reclaim_tip_resolution_failure_carries_underlying_gh_error(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, _c1, _c2, _c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commit_errors={
            "main": "TLS handshake timeout (x509: certificate signed by unknown authority)"
        }
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is False
    assert result.error is not None
    assert "tip" in result.error
    assert "TLS handshake timeout" in result.error
    assert "certificate signed by unknown authority" in result.error
    assert gh.list_calls == 0
    assert gh.cancel_calls == []


def test_reclaim_cancel_error_is_recorded_not_fatal(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 666, "head_sha": c1, "status": "queued", "created_at": "t1"},
            {"id": 777, "head_sha": c2, "status": "queued", "created_at": "t2"},
        ],
        cancel_ok_overrides={666: False},
    )
    result = reclaim_superseded_main_ci_runs(gh, repo_root)
    assert result.ok is True
    assert [r.run_id for r in result.cancelled] == [777]
    assert len(result.cancel_errors) == 1
    assert "666" in result.cancel_errors[0]
    assert sorted(gh.cancel_calls) == [666, 777]


def test_reclaim_uses_configured_workflow_filename_and_default_branch(
    repo_with_history: tuple[Path, str, str, str, str],
) -> None:
    repo_root, c1, _c2, c3, _d1 = repo_with_history
    gh = FakeGh(
        tip_commits={"main": {"sha": c3}},
        workflow_runs=[
            {"id": 888, "head_sha": c1, "status": "queued", "created_at": "t1"},
        ],
    )
    result = reclaim_superseded_main_ci_runs(
        gh, repo_root, default_branch="main", workflow_filename="tests.yml"
    )
    assert result.ok is True
    assert gh.list_calls == 1
    assert [r.run_id for r in result.cancelled] == [888]
