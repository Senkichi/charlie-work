from __future__ import annotations

from pathlib import Path

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import (
    _ack_unauthorized_merge,
    _arm_unauthorized_merge_tripwire,
    _merged_worker_pr,
)
from _fake_transport import FakeAdapter, make_github, ok, sent
from charlie_work import github as github_module
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401
import json
from charlie_work.state import load_state


def test_unauthorized_merge_tripwire_arms_instead_of_flagging_history(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.state import load_state
    from charlie_work.workflow import UNAUTHORIZED_MERGE_BASELINE_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    history = [
        _merged_worker_pr(101, 91, "sha-101"),
        _merged_worker_pr(102, 92, "sha-102"),
    ]

    assert app._detect_unauthorized_merges(history) == [], (
        "the arming pass must report nothing, not the whole backlog"
    )

    state = load_state(paths.state_file)
    baseline = state.get(UNAUTHORIZED_MERGE_BASELINE_KEY)
    assert isinstance(baseline, dict), "arming must persist a baseline to state.json"
    assert baseline["pre_existing_prs"] == [101, 102]
    assert baseline["armed_at"]

    armed = [e for e in state["events"] if e["kind"] == "unauthorized_merge_baseline_armed"]
    assert len(armed) == 1
    assert armed[0]["payload"]["pre_existing_count"] == 2
    assert armed[0]["payload"]["pre_existing_prs"] == [101, 102]


def test_unauthorized_merge_tripwire_flags_merges_after_arming(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    history = [_merged_worker_pr(101, 91, "sha-101")]
    assert app._detect_unauthorized_merges(history) == []

    later = [*history, _merged_worker_pr(99, 89, "sha-99")]
    detected = app._detect_unauthorized_merges(later)

    assert [d["pr"] for d in detected] == [99], (
        f"only the post-arming merge may be flagged, got {detected}"
    )
    assert detected[0]["issue"] == 89
    assert detected[0]["live_head_sha"] == "sha-99"


def test_unauthorized_merge_baseline_arms_once_and_does_not_widen(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.state import load_state
    from charlie_work.workflow import UNAUTHORIZED_MERGE_BASELINE_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    assert app._detect_unauthorized_merges([_merged_worker_pr(101, 91, "sha-101")]) == []
    first = load_state(paths.state_file)[UNAUTHORIZED_MERGE_BASELINE_KEY]

    grown = [_merged_worker_pr(101, 91, "sha-101"), _merged_worker_pr(102, 92, "sha-102")]
    for _ in range(3):
        assert [d["pr"] for d in app._detect_unauthorized_merges(grown)] == [102]

    after = load_state(paths.state_file)[UNAUTHORIZED_MERGE_BASELINE_KEY]
    assert after == first, "the baseline must be written once and never widened"


def test_unauthorized_merge_tripwire_does_not_arm_when_pr_fetch_fails(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.state import load_state
    from charlie_work.workflow import UNAUTHORIZED_MERGE_BASELINE_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FakeGitHubFailingMergedList(FakeGitHub):
        def merged_pr_list(self):
            raise github_module.GitHubError("gh unavailable")

    app = OrchestratorApp(tmp_path, paths, config, FakeGitHubFailingMergedList())

    assert app._detect_unauthorized_merges() == []
    assert UNAUTHORIZED_MERGE_BASELINE_KEY not in load_state(paths.state_file), (
        "a failed fetch must leave the tripwire unarmed so it can arm from real data later"
    )

    app.gh = FakeGitHub()  # type: ignore[assignment]
    assert app._detect_unauthorized_merges([_merged_worker_pr(101, 91, "sha-101")]) == []
    assert load_state(paths.state_file)[UNAUTHORIZED_MERGE_BASELINE_KEY]["pre_existing_prs"] == [
        101
    ]


def test_unauthorized_merge_baseline_arming_writes_nothing_in_dry_run(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.state import load_state
    from charlie_work.workflow import UNAUTHORIZED_MERGE_BASELINE_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub(), dry_run=True)

    assert app._detect_unauthorized_merges([_merged_worker_pr(101, 91, "sha-101")]) == []
    assert UNAUTHORIZED_MERGE_BASELINE_KEY not in load_state(paths.state_file), (
        "dry-run must leave no baseline behind"
    )


def test_unauthorized_merge_ack_suppresses_acknowledged_finding(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)

    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [
        _merged_worker_pr(1408, 1404, "sha-1408"),
        _merged_worker_pr(1392, 1268, "sha-1392"),
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    detected = app._detect_unauthorized_merges(fake_gh.prs)
    assert sorted(d["pr"] for d in detected) == [1392, 1408]

    _ack_unauthorized_merge(paths, 1408, "root cause fixed in #672")
    _ack_unauthorized_merge(paths, 1392, "root cause fixed in #672")

    assert app._detect_unauthorized_merges(fake_gh.prs) == [], (
        "an acknowledged finding must not be re-reported on every pass"
    )

    new_prs = [*fake_gh.prs, _merged_worker_pr(1500, 1501, "sha-1500")]
    detected_after = app._detect_unauthorized_merges(new_prs)
    assert [d["pr"] for d in detected_after] == [1500]


def test_unauthorized_merge_ack_does_not_suppress_unacked(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    _ack_unauthorized_merge(paths, 1408, "fixed")

    fake_gh = FakeGitHub()
    prs = [
        _merged_worker_pr(1408, 1404, "sha-1408"),
        _merged_worker_pr(1392, 1268, "sha-1392"),
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    detected = app._detect_unauthorized_merges(prs)
    assert [d["pr"] for d in detected] == [1392], (
        "acking #1408 must not also suppress the unrelated #1392 finding"
    )


def test_detect_unauthorized_merges_flags_worker_self_merge(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)

    class FakeGitHubWithMergedWorkerPR(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.prs = [
                {
                    "number": 501,
                    "title": "fix: worker self-merge",
                    "url": "https://example.test/pull/501",
                    "headRefName": "agent/issue-494-fix",
                    "baseRefName": "main",
                    "headRefOid": "sha-501",
                    "state": "MERGED",
                    "isCrossRepository": False,
                    "body": "Closes #494",
                    "labels": [],
                },
                {
                    "number": 502,
                    "title": "fix: approved merge",
                    "url": "https://example.test/pull/502",
                    "headRefName": "agent/issue-495-fix",
                    "baseRefName": "main",
                    "headRefOid": "sha-502",
                    "state": "MERGED",
                    "isCrossRepository": False,
                    "body": "Closes #495",
                    "labels": [],
                },
            ]

    fake_gh = FakeGitHubWithMergedWorkerPR()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-502"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": "sha-502",
            }
        ),
        encoding="utf-8",
    )

    detected = app._detect_unauthorized_merges()

    assert len(detected) == 1
    assert detected[0]["pr"] == 501
    assert detected[0]["issue"] == 494
    assert detected[0]["decision"] == "missing"


def test_detect_unauthorized_merges_flags_approved_sha_mismatch(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)

    class FakeGitHubWithMergedWorkerPR(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.prs = [
                {
                    "number": 503,
                    "title": "fix: approved but then amended",
                    "url": "https://example.test/pull/503",
                    "headRefName": "agent/issue-496-fix",
                    "baseRefName": "main",
                    "headRefOid": "sha-503-final",
                    "state": "MERGED",
                    "isCrossRepository": False,
                    "body": "Closes #496",
                    "labels": [],
                },
            ]

    fake_gh = FakeGitHubWithMergedWorkerPR()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = paths.prs / "pr-503"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "approved",
                "reviewed_head_sha": "sha-503-reviewed",
            }
        ),
        encoding="utf-8",
    )

    detected = app._detect_unauthorized_merges()

    assert len(detected) == 1
    assert detected[0]["pr"] == 503
    assert detected[0]["issue"] == 496
    assert detected[0]["decision"] == "approved"
    assert detected[0]["reviewed_head_sha"] == "sha-503-reviewed"
    assert detected[0]["live_head_sha"] == "sha-503-final"


def test_detect_unauthorized_merges_reuses_dispatch_merged_prs(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    class CountingFakeGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.merged_pr_list_calls = 0

        def merged_pr_list(self):
            self.merged_pr_list_calls += 1
            return super().merged_pr_list()

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    fake_gh = CountingFakeGitHub()
    fake_gh.prs = [
        {
            "number": 501,
            "title": "fix: worker self-merge",
            "url": "https://example.test/pull/501",
            "headRefName": "agent/issue-494-fix",
            "baseRefName": "main",
            "headRefOid": "sha-501",
            "state": "MERGED",
            "isCrossRepository": False,
            "body": "Closes #494",
            "labels": [],
        },
    ]

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)
    assert result.data.get("merged_prs") == fake_gh.prs
    assert fake_gh.merged_pr_list_calls == 1

    detected = app._detect_unauthorized_merges(result.data["merged_prs"])
    assert fake_gh.merged_pr_list_calls == 1
    assert len(detected) == 1
    assert detected[0]["pr"] == 501


def test_detect_unauthorized_merges_against_real_rest_merged_pr_list(
    monkeypatch, tmp_path: Path
) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths

    merged_head_sha = "27a20fbd9c1e4d3a8f5b6c7d8e9f0a1b2c3d4e5f"
    rest_page = [
        {
            "number": 501,
            "title": "fix: a worker branch that got merged",
            "body": "Closes #494",
            "merged_at": "2026-07-20T20:19:07Z",
            "head": {
                "ref": "agent/issue-494-fix",
                "sha": merged_head_sha,
                "repo": {"full_name": "o/r"},
            },
            "base": {"repo": {"full_name": "o/r"}},
        }
    ]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok(rest_page), ok([])]))

    merged_prs = gh.merged_pr_list()
    assert sent(http)[0] == ("GET", "repos/{owner}/{repo}/pulls", None)
    assert len(merged_prs) == 1
    assert merged_prs[0]["headRefOid"] == merged_head_sha, (
        "merged_pr_list() must map REST head.sha onto headRefOid (#631) — "
        "without it the tripwire below cannot compare SHAs at all"
    )

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    pr_dir = paths.prs / "pr-501"
    pr_dir.mkdir(parents=True, exist_ok=True)
    decision_path = pr_dir / "review-decision.json"

    decision_path.write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": merged_head_sha}),
        encoding="utf-8",
    )
    assert app._detect_unauthorized_merges(merged_prs) == []

    decision_path.write_text(
        json.dumps({"decision": "approved", "reviewed_head_sha": "stale-review-sha"}),
        encoding="utf-8",
    )
    detected = app._detect_unauthorized_merges(merged_prs)

    assert len(detected) == 1
    assert detected[0]["pr"] == 501
    assert detected[0]["issue"] == 494
    assert detected[0]["decision"] == "approved"
    assert detected[0]["reviewed_head_sha"] == "stale-review-sha"
    assert detected[0]["live_head_sha"] == merged_head_sha


def test_ack_unauthorized_merge_records_ack_and_event(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.workflow import UNAUTHORIZED_MERGE_ACK_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    result = app.ack_unauthorized_merge(1408, "root cause fixed in #672", by="operator")

    assert result.ok is True
    state = load_state(paths.state_file)
    acks = state.get(UNAUTHORIZED_MERGE_ACK_KEY)
    assert isinstance(acks, dict), "ack must persist an ack set to state.json"
    entry = acks["1408"]
    assert entry["reason"] == "root cause fixed in #672"
    assert entry["acknowledged_at"]
    assert entry["by"] == "operator"

    acked = [e for e in state["events"] if e["kind"] == "unauthorized_merge_acknowledged"]
    assert len(acked) == 1
    assert acked[0]["payload"]["pr"] == 1408
    assert acked[0]["payload"]["reason"] == "root cause fixed in #672"
    assert acked[0]["payload"]["by"] == "operator"


def test_ack_unauthorized_merge_requires_reason(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.workflow import UNAUTHORIZED_MERGE_ACK_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    result = app.ack_unauthorized_merge(1408, "   ")
    assert result.ok is False
    assert "reason" in result.message.lower()
    assert UNAUTHORIZED_MERGE_ACK_KEY not in load_state(paths.state_file), (
        "a rejected ack must not have written anything to state"
    )


def test_ack_unauthorized_merge_updates_existing_ack(tmp_path: Path) -> None:
    from charlie_work.config import OrchestratorConfig
    from charlie_work.paths import runtime_paths
    from charlie_work.workflow import UNAUTHORIZED_MERGE_ACK_KEY

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    app.ack_unauthorized_merge(1408, "initial triage", by="alice")
    first = load_state(paths.state_file)[UNAUTHORIZED_MERGE_ACK_KEY]["1408"]

    app.ack_unauthorized_merge(1408, "root cause fixed in #672", by="bob")
    second = load_state(paths.state_file)[UNAUTHORIZED_MERGE_ACK_KEY]["1408"]

    assert len(load_state(paths.state_file)[UNAUTHORIZED_MERGE_ACK_KEY]) == 1, (
        "re-acking must not duplicate the entry"
    )
    assert second["reason"] == "root cause fixed in #672"
    assert second["by"] == "bob"
    assert second["acknowledged_at"] >= first["acknowledged_at"]
