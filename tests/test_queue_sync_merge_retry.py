from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import _arm_unauthorized_merge_tripwire
from charlie_work import github as github_module
from charlie_work.config import AutoMergeConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp, OrchestratorConfig


class FlakyFakeGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.commit_fail_counts: dict[str, int] = {}
        self.compare_fail_counts: dict[tuple[str, str], int] = {}
        self.commit_calls: dict[str, int] = {}
        self.compare_calls: dict[tuple[str, str], int] = {}

    def commit(self, sha: str) -> github_module.GitHubRunResult:
        self.commit_calls[sha] = self.commit_calls.get(sha, 0) + 1
        remaining = self.commit_fail_counts.get(sha, 0)
        if remaining > 0:
            self.commit_fail_counts[sha] = remaining - 1
            return github_module.GitHubRunResult(
                ok=False,
                returncode=1,
                stdout="",
                stderr="simulated transient failure",
                value=None,
                error=f"simulated transient commit fetch failure for {sha}",
            )
        return super().commit(sha)

    def compare(self, base: str, head: str) -> dict[str, Any] | None:
        key = (base, head)
        self.compare_calls[key] = self.compare_calls.get(key, 0) + 1
        remaining = self.compare_fail_counts.get(key, 0)
        if remaining > 0:
            self.compare_fail_counts[key] = remaining - 1
            return None
        return super().compare(base, head)


def _arm_queue_sync_fixture(
    fake_gh: FlakyFakeGitHub,
    paths,
    *,
    pr_number: int = 701,
    issue_number: int = 701,
    reviewed_head_sha: str = "sha-approved",
    live_head_sha: str = "sha-syncmerge",
    merge_commit_sha: str = "sha-landing",
    pre_merge_base: str = "sha-premerge-base",
    other_parent: str = "sha-main-tip",
    live_head_parents: list[str] | None = None,
    author_login: str = "aviator-app[bot]",
    committer_login: str = "web-flow",
    committer_name: str = "GitHub",
    compare_status: str = "behind",
) -> None:
    fake_gh.prs = [
        {
            "number": pr_number,
            "title": f"fix: queue sync merge #{pr_number}",
            "url": f"https://example.test/pull/{pr_number}",
            "headRefName": f"agent/issue-{issue_number}-fix",
            "baseRefName": "main",
            "headRefOid": live_head_sha,
            "mergeCommitOid": merge_commit_sha,
            "state": "MERGED",
            "isCrossRepository": False,
            "body": f"Closes #{issue_number}",
            "labels": [],
        },
    ]

    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": reviewed_head_sha}),
        encoding="utf-8",
    )

    actual_parents = (
        live_head_parents if live_head_parents is not None else [reviewed_head_sha, other_parent]
    )
    fake_gh.commits[live_head_sha] = {
        "parents": [{"sha": p} for p in actual_parents],
        "author": {"login": author_login},
        "committer": {"login": committer_login},
        "commit": {"committer": {"name": committer_name}},
    }
    fake_gh.commits[merge_commit_sha] = {"parents": [{"sha": pre_merge_base}]}
    fake_gh.compare_overrides[(pre_merge_base, other_parent)] = {"status": compare_status}


def _queue_sync_app(tmp_path: Path) -> tuple[OrchestratorApp, Any, FlakyFakeGitHub]:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(queue_bot_login="aviator-app[bot]"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    fake_gh = FlakyFakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, paths, fake_gh


def test_queue_sync_merge_covered_retries_transient_live_head_fetch_failure(
    tmp_path: Path,
) -> None:
    app, paths, fake_gh = _queue_sync_app(tmp_path)
    _arm_queue_sync_fixture(fake_gh, paths)
    fake_gh.commit_fail_counts["sha-syncmerge"] = 1

    detected = app._detect_unauthorized_merges()

    assert detected == []
    covered_events = query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")
    assert len(covered_events) == 1
    assert covered_events[0]["pr_number"] == 701
    assert fake_gh.commit_calls["sha-syncmerge"] == 2
    assert query_events(paths.state_file, kind="unauthorized_merge_detected") == []


def test_queue_sync_merge_covered_exhausted_retries_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import queue_sync_coverage as queue_sync_coverage_module

    sleeps: list[float] = []
    monkeypatch.setattr(
        queue_sync_coverage_module, "_QUEUE_SYNC_RETRY_SLEEP", sleeps.append, raising=False
    )

    app, paths, fake_gh = _queue_sync_app(tmp_path)
    _arm_queue_sync_fixture(fake_gh, paths)
    fake_gh.commit_fail_counts["sha-syncmerge"] = 3

    started = time.perf_counter()
    detected = app._detect_unauthorized_merges()
    elapsed = time.perf_counter() - started

    assert sleeps == [1, 2]
    assert elapsed < 5, f"retry backoff appears to have slept for real: {elapsed:.2f}s elapsed"
    assert fake_gh.commit_calls["sha-syncmerge"] == 3

    assert len(detected) == 1
    assert detected[0]["pr"] == 701

    detected_events = query_events(paths.state_file, kind="unauthorized_merge_detected")
    assert len(detected_events) == 1
    payload = detected_events[0]["payload"]
    assert payload["coverage_check"] == "indeterminate"
    assert payload["coverage_check_error"]
    assert payload.get("coverage_reason") is None


def test_queue_sync_merge_covered_determined_shape_no_retry(tmp_path: Path) -> None:
    app, paths, fake_gh = _queue_sync_app(tmp_path)
    _arm_queue_sync_fixture(
        fake_gh,
        paths,
        live_head_parents=["sha-approved", "sha-main-tip", "sha-extra-parent"],
    )

    detected = app._detect_unauthorized_merges()

    assert len(detected) == 1
    assert detected[0]["pr"] == 701
    assert fake_gh.commit_calls == {"sha-syncmerge": 1}
    assert fake_gh.compare_calls == {}

    detected_events = query_events(paths.state_file, kind="unauthorized_merge_detected")
    assert len(detected_events) == 1
    payload = detected_events[0]["payload"]
    assert payload["coverage_check"] == "not_covered"
    assert payload["coverage_reason"]
    assert payload.get("coverage_check_error") is None


def test_queue_sync_merge_covered_retries_transient_compare_failure(tmp_path: Path) -> None:
    app, paths, fake_gh = _queue_sync_app(tmp_path)
    _arm_queue_sync_fixture(fake_gh, paths)
    fake_gh.compare_fail_counts[("sha-premerge-base", "sha-main-tip")] = 2

    detected = app._detect_unauthorized_merges()

    assert detected == []
    covered_events = query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")
    assert len(covered_events) == 1
    assert fake_gh.compare_calls[("sha-premerge-base", "sha-main-tip")] == 3
