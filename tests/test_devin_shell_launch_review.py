from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work import devin_shell
from charlie_work.devin_shell import launch_devin_session, read_session_records
from charlie_work.worker import iter_workers
from charlie_work.worktree import WorktreeInfo


def test_review_launch_uses_review_checkout_and_tears_down_on_spawn_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    prompt_path = tmp_path / "review-prompt.md"
    prompt_path.write_text("review the diff\n", encoding="utf-8")

    pr_number = 77
    branch = "agent/issue-7-fix"
    head_sha = "a" * 40

    checkout_calls: list[dict[str, Any]] = []
    teardown_calls: list[dict[str, Any]] = []

    def fake_create_review_checkout(
        repo_root_arg: Path,
        pr_number_arg: int,
        head_sha_arg: str,
        *,
        reviews_dir: Path,
    ) -> WorktreeInfo:
        checkout_calls.append(
            {
                "repo_root": repo_root_arg,
                "pr_number": pr_number_arg,
                "head_sha": head_sha_arg,
                "reviews_dir": reviews_dir,
            }
        )
        checkout_path = reviews_dir / f"pr-{pr_number_arg}"
        checkout_path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=checkout_path, branch=head_sha_arg, venv_junction=None)

    def fake_remove_review_checkout(
        repo_root_arg: Path, pr_number_arg: int, *, reviews_dir: Path
    ) -> bool:
        teardown_calls.append(
            {
                "repo_root": repo_root_arg,
                "pr_number": pr_number_arg,
                "reviews_dir": reviews_dir,
            }
        )
        return True

    def _forbid_worker_worktree_path(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "review=True must not touch the worker worktree path (create_worktree/remove_worktree)"
        )

    monkeypatch.setattr(launch_checkout, "create_worktree", _forbid_worker_worktree_path)
    monkeypatch.setattr(launch_checkout, "remove_worktree", _forbid_worker_worktree_path)
    monkeypatch.setattr(launch_checkout, "create_review_checkout", fake_create_review_checkout)
    monkeypatch.setattr(launch_checkout, "remove_review_checkout", fake_remove_review_checkout)

    popen_calls: list[dict[str, Any]] = []
    spawn_failure = {"enabled": False}

    def fake_popen_worker(args: Any, **kwargs: Any) -> Any:
        popen_calls.append({"argv": list(args), "cwd": kwargs.get("cwd")})
        if spawn_failure["enabled"]:
            raise OSError("simulated devin CLI spawn failure")
        return SimpleNamespace(pid=424242)

    monkeypatch.setattr(devin_shell, "popen_worker", fake_popen_worker)

    record = launch_devin_session(
        pr_number,
        branch,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review=True,
        head_sha=head_sha,
    )

    assert record.error is None
    assert record.pid == 424242
    assert checkout_calls == [
        {
            "repo_root": repo_root,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "reviews_dir": reviews_dir,
        }
    ]
    assert record.worktree_path == str(reviews_dir / f"pr-{pr_number}")
    assert popen_calls[0]["cwd"] == str(reviews_dir / f"pr-{pr_number}")
    assert teardown_calls == []

    assert "--permission-mode" not in record.command
    assert "dangerous" not in record.command

    sidecar_path = reviews_dir / f"issue-{pr_number}.json"
    assert sidecar_path.is_file()
    (persisted,) = read_session_records(reviews_dir)
    assert persisted.issue_number == pr_number
    assert persisted.pid == record.pid
    (view,) = iter_workers(reviews_dir)
    assert view.adapter_kind == "devin"
    assert view.issue_number == pr_number

    spawn_failure["enabled"] = True

    failed = launch_devin_session(
        pr_number,
        branch,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review=True,
        head_sha=head_sha,
    )

    assert failed.pid is None
    assert failed.error is not None
    assert "failed to launch devin" in failed.error
    assert len(checkout_calls) == 2
    assert teardown_calls == [
        {
            "repo_root": repo_root,
            "pr_number": pr_number,
            "reviews_dir": reviews_dir,
        }
    ]

    payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert payload["pid"] is None
    assert "failed to launch devin" in payload["error"]
