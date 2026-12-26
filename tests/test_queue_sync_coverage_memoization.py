from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import _arm_unauthorized_merge_tripwire
from charlie_work import layout, queue_sync_coverage_cache
from charlie_work.config import AutoMergeConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp, OrchestratorConfig


class CountingFakeGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.commit_calls: dict[str, int] = {}
        self.compare_calls: dict[tuple[str, str], int] = {}

    def commit(self, sha: str):
        self.commit_calls[sha] = self.commit_calls.get(sha, 0) + 1
        return super().commit(sha)

    def compare(self, base: str, head: str):
        key = (base, head)
        self.compare_calls[key] = self.compare_calls.get(key, 0) + 1
        return super().compare(base, head)


def _app(tmp_path: Path) -> tuple[OrchestratorApp, Any, CountingFakeGitHub]:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(queue_bot_login="aviator-app[bot]"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    fake_gh = CountingFakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, paths, fake_gh


def _covered_pr(
    fake_gh: CountingFakeGitHub,
    paths: Any,
    *,
    pr_number: int = 701,
    issue_number: int = 701,
    reviewed_head_sha: str = "sha-approved",
    live_head_sha: str = "sha-syncmerge",
    merge_commit_sha: str = "sha-landing",
    pre_merge_base: str = "sha-premerge-base",
    other_parent: str = "sha-main-tip",
) -> dict[str, Any]:
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": reviewed_head_sha}),
        encoding="utf-8",
    )
    fake_gh.commits[live_head_sha] = {
        "parents": [{"sha": reviewed_head_sha}, {"sha": other_parent}],
        "author": {"login": "aviator-app[bot]"},
        "committer": {"login": "web-flow"},
        "commit": {"committer": {"name": "GitHub"}},
    }
    fake_gh.commits[merge_commit_sha] = {"parents": [{"sha": pre_merge_base}]}
    fake_gh.compare_overrides[(pre_merge_base, other_parent)] = {"status": "behind"}
    return {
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
    }


def _arm_covered_queue_sync_fixture(
    fake_gh: CountingFakeGitHub, paths: Any, **kwargs: Any
) -> None:
    fake_gh.prs = [_covered_pr(fake_gh, paths, **kwargs)]


def _arm_uncovered_queue_sync_fixture(
    fake_gh: CountingFakeGitHub,
    paths: Any,
    *,
    pr_number: int = 801,
    issue_number: int = 801,
    reviewed_head_sha: str = "sha-approved-uncovered",
    live_head_sha: str = "sha-badmerge",
) -> None:
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": reviewed_head_sha}),
        encoding="utf-8",
    )
    fake_gh.commits[live_head_sha] = {
        "parents": [{"sha": reviewed_head_sha}, {"sha": "sha-x"}, {"sha": "sha-y"}],
    }
    fake_gh.prs = [
        {
            "number": pr_number,
            "title": f"fix: bad merge #{pr_number}",
            "url": f"https://example.test/pull/{pr_number}",
            "headRefName": f"agent/issue-{issue_number}-fix",
            "baseRefName": "main",
            "headRefOid": live_head_sha,
            "mergeCommitOid": "sha-unused-landing",
            "state": "MERGED",
            "isCrossRepository": False,
            "body": f"Closes #{issue_number}",
            "labels": [],
        },
    ]


def test_second_pass_makes_zero_verification_calls_for_covered_pr(tmp_path: Path) -> None:
    app, paths, fake_gh = _app(tmp_path)
    _arm_covered_queue_sync_fixture(fake_gh, paths)

    first = app._detect_unauthorized_merges()
    assert first == []
    assert fake_gh.commit_calls == {"sha-syncmerge": 1, "sha-landing": 1}
    assert fake_gh.compare_calls == {("sha-premerge-base", "sha-main-tip"): 1}
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 1

    second = app._detect_unauthorized_merges()
    assert second == []
    assert fake_gh.commit_calls == {"sha-syncmerge": 1, "sha-landing": 1}
    assert fake_gh.compare_calls == {("sha-premerge-base", "sha-main-tip"): 1}
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 1


def test_uncovered_pr_rechecked_every_pass(tmp_path: Path) -> None:
    app, paths, fake_gh = _app(tmp_path)
    _arm_uncovered_queue_sync_fixture(fake_gh, paths)

    first = app._detect_unauthorized_merges()
    assert len(first) == 1
    assert first[0]["pr"] == 801
    assert fake_gh.commit_calls == {"sha-badmerge": 1}

    second = app._detect_unauthorized_merges()
    assert len(second) == 1
    assert fake_gh.commit_calls == {"sha-badmerge": 2}

    assert query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered") == []


def test_new_merged_pr_is_independently_verified(tmp_path: Path) -> None:
    app, paths, fake_gh = _app(tmp_path)
    pr_701 = _covered_pr(fake_gh, paths, pr_number=701, issue_number=701)
    fake_gh.prs = [pr_701]

    first = app._detect_unauthorized_merges()
    assert first == []
    assert fake_gh.commit_calls == {"sha-syncmerge": 1, "sha-landing": 1}

    pr_702 = _covered_pr(
        fake_gh,
        paths,
        pr_number=702,
        issue_number=702,
        reviewed_head_sha="sha-approved-2",
        live_head_sha="sha-syncmerge-2",
        merge_commit_sha="sha-landing-2",
        pre_merge_base="sha-premerge-base-2",
        other_parent="sha-main-tip-2",
    )
    fake_gh.prs = [pr_701, pr_702]

    second = app._detect_unauthorized_merges()
    assert second == []
    assert fake_gh.commit_calls == {
        "sha-syncmerge": 1,
        "sha-landing": 1,
        "sha-syncmerge-2": 1,
        "sha-landing-2": 1,
    }
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 2


def test_corrupt_cache_file_degrades_to_reverify(tmp_path: Path) -> None:
    app, paths, fake_gh = _app(tmp_path)
    _arm_covered_queue_sync_fixture(fake_gh, paths)

    app._detect_unauthorized_merges()
    assert fake_gh.commit_calls == {"sha-syncmerge": 1, "sha-landing": 1}

    cache_path = layout.queue_sync_coverage_cache_path(paths.root)
    assert cache_path.exists()
    cache_path.write_text("{ not valid json", encoding="utf-8")

    detected = app._detect_unauthorized_merges()
    assert detected == []
    assert fake_gh.commit_calls == {"sha-syncmerge": 2, "sha-landing": 2}
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 2

    restored = json.loads(cache_path.read_text(encoding="utf-8"))
    assert isinstance(restored.get("covered"), dict)
    assert len(restored["covered"]) == 1


def test_cache_hit_does_not_survive_bot_login_config_change(tmp_path: Path) -> None:
    app, paths, fake_gh = _app(tmp_path)
    _arm_covered_queue_sync_fixture(fake_gh, paths)

    first = app._detect_unauthorized_merges()
    assert first == []
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 1

    unset_config = OrchestratorConfig(auto_merge=AutoMergeConfig(queue_bot_login=None))
    app_unset = OrchestratorApp(tmp_path, paths, unset_config, fake_gh)

    second = app_unset._detect_unauthorized_merges()
    assert len(second) == 1
    assert second[0]["pr"] == 701
    assert second[0]["coverage_check"] == "not_covered"
    assert second[0]["coverage_reason"] == "auto_merge.queue_bot_login not configured"
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 1


def test_indeterminate_verdict_never_memoized(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work import queue_sync_coverage as queue_sync_coverage_module

    monkeypatch.setattr(
        queue_sync_coverage_module,
        "_QUEUE_SYNC_RETRY_SLEEP",
        lambda _seconds: None,
        raising=False,
    )

    app, paths, fake_gh = _app(tmp_path)
    pr = _covered_pr(fake_gh, paths)
    fake_gh.prs = [pr]
    del fake_gh.commits["sha-syncmerge"]

    first = app._detect_unauthorized_merges()
    assert len(first) == 1
    assert first[0]["coverage_check"] == "indeterminate"
    assert fake_gh.commit_calls["sha-syncmerge"] == 3

    cache_path = layout.queue_sync_coverage_cache_path(paths.root)
    assert not cache_path.exists()

    second = app._detect_unauthorized_merges()
    assert len(second) == 1
    assert second[0]["coverage_check"] == "indeterminate"
    assert fake_gh.commit_calls["sha-syncmerge"] == 6
    assert not cache_path.exists()


def test_reap_pass_survives_os_error_during_cache_write(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work import queue_sync_coverage_cache as cache_module

    app, paths, fake_gh = _app(tmp_path)
    _arm_covered_queue_sync_fixture(fake_gh, paths)

    def _boom(path_arg: Path, entries: dict[str, str]) -> None:  # noqa: ANN001
        raise OSError("simulated ENOSPC")

    monkeypatch.setattr(cache_module, "_save_cache", _boom)

    result = app._detect_unauthorized_merges()
    assert result == []
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 1


def test_dry_run_pass_does_not_touch_coverage_cache(tmp_path: Path) -> None:
    config = OrchestratorConfig(auto_merge=AutoMergeConfig(queue_bot_login=_BOT_LOGIN))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    fake_gh = CountingFakeGitHub()
    dry_app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _arm_covered_queue_sync_fixture(fake_gh, paths)

    result = dry_app._detect_unauthorized_merges()
    assert result == []
    assert fake_gh.commit_calls == {"sha-syncmerge": 1, "sha-landing": 1}

    cache_path = layout.queue_sync_coverage_cache_path(paths.root)
    assert not cache_path.exists()

    real_app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    real_result = real_app._detect_unauthorized_merges()
    assert real_result == []
    assert fake_gh.commit_calls == {"sha-syncmerge": 2, "sha-landing": 2}
    assert len(query_events(paths.state_file, kind="unauthorized_merge_queue_sync_covered")) == 2
    assert cache_path.exists()


_BOT_LOGIN = "aviator-app[bot]"


def test_is_covered_cached_round_trips_through_record_covered(tmp_path: Path) -> None:
    path = tmp_path / "queue-sync-coverage-cache.json"
    assert not queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )

    assert queue_sync_coverage_cache.record_covered(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )

    assert queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )
    assert not queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="c", queue_bot_login=_BOT_LOGIN
    )


def test_record_covered_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    assert queue_sync_coverage_cache.record_covered(
        path, pr_number=5, reviewed_head_sha="x", live_head_sha="y", queue_bot_login=_BOT_LOGIN
    )
    assert queue_sync_coverage_cache.record_covered(
        path, pr_number=5, reviewed_head_sha="x", live_head_sha="y", queue_bot_login=_BOT_LOGIN
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["covered"]) == 1


def test_is_covered_cached_false_for_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "does-not-exist.json"
    assert not queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )


def test_is_covered_cached_false_for_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_text("not json at all", encoding="utf-8")
    assert not queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )


def test_is_covered_cached_false_for_wrong_shaped_file(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({"covered": "not-a-dict"}), encoding="utf-8")
    assert not queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )


def test_is_covered_cached_scoped_to_queue_bot_login(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    assert queue_sync_coverage_cache.record_covered(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )

    assert queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )
    assert not queue_sync_coverage_cache.is_covered_cached(
        path,
        pr_number=1,
        reviewed_head_sha="a",
        live_head_sha="b",
        queue_bot_login="a-different-bot[bot]",
    )
    assert not queue_sync_coverage_cache.is_covered_cached(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=""
    )


def test_record_covered_returns_false_when_lock_busy(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work import queue_sync_coverage_cache as cache_module
    from charlie_work.state import StateLockBusy

    def _always_busy(path_arg: Path):  # noqa: ANN001
        raise StateLockBusy("simulated contention")

    monkeypatch.setattr(cache_module, "advisory_file_lock", _always_busy)

    path = tmp_path / "cache.json"
    result = queue_sync_coverage_cache.record_covered(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )
    assert result is False
    assert not path.exists()


def test_record_covered_returns_false_on_os_error(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work import queue_sync_coverage_cache as cache_module

    def _boom(path_arg: Path, entries: dict[str, str]) -> None:  # noqa: ANN001
        raise OSError("simulated ENOSPC")

    monkeypatch.setattr(cache_module, "_save_cache", _boom)

    path = tmp_path / "cache.json"
    result = queue_sync_coverage_cache.record_covered(
        path, pr_number=1, reviewed_head_sha="a", live_head_sha="b", queue_bot_login=_BOT_LOGIN
    )
    assert result is False
    assert not path.exists()
