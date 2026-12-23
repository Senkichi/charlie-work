from __future__ import annotations

from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work import github as github_module
from charlie_work.config import (
    DispatchConfig,
    OrchestratorConfig,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import (
    load_state,
    save_state,
)
from charlie_work.workflow import OrchestratorApp
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_dispatch_merged_pr_list_called_once_per_pass(tmp_path: Path) -> None:
    config = OrchestratorConfig(dispatch=DispatchConfig(default_limit=1))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    ready = config.labels.ready

    class CountingFakeGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.merged_pr_list_calls = 0

        def merged_pr_list(self):
            self.merged_pr_list_calls += 1
            return super().merged_pr_list()

    fake_gh = CountingFakeGitHub()
    fake_gh.issues = [
        {
            "number": 101,
            "title": "Closed issue",
            "url": "https://example.test/issues/101",
            "body": "body one",
            "labels": [{"name": ready}],
            "state": "CLOSED",
            "createdAt": "2026-01-01T00:00:00Z",
        },
        {
            "number": 102,
            "title": "Open issue",
            "url": "https://example.test/issues/102",
            "body": "body two",
            "labels": [{"name": ready}],
            "state": "OPEN",
            "createdAt": "2026-01-02T00:00:00Z",
        },
    ]
    fake_gh.prs = [
        {
            "number": 201,
            "title": "Fix #101",
            "url": "https://example.test/pull/201",
            "headRefName": "agent/issue-101-fix",
            "baseRefName": "main",
            "headRefOid": "sha-101",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #101",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        },
    ]

    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.dispatch()

    assert result.ok is True
    assert fake_gh.merged_pr_list_calls == 1
    assert result.data["merged_pr_closed_issue_numbers"] == [101]
    assert result.data["selected_count"] == 1


def test_dispatch_merged_pr_bound_exclusion_unaffected_by_rearm(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "agent/issue-123-fix-search"
    fake_gh.prs[0]["title"] = "Fix #123: search"
    fake_gh.prs[0]["body"] = "Closes #123\n\nTests: regression coverage added."

    seed = load_state(paths.state_file)
    seed["issues"]["123"] = {
        "number": 123,
        "merged_pr_mention_flagged_at": "2026-01-01T00:00:00Z",
        "mention_rearmed_at": "2026-01-02T00:00:00Z",
    }
    save_state(paths.state_file, seed)

    result = app.dispatch(limit=1)
    assert result.ok is True
    assert 123 in result.data["merged_pr_referenced_issue_numbers"]
    assert 123 in fake_gh.closed_issues
    assert result.data["selected_count"] == 0


def test_dispatch_ignores_cross_repo_pr_mentioning_ready_issue(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "some-fork-branch"
    fake_gh.prs[0]["title"] = "unrelated fork PR"
    fake_gh.prs[0]["body"] = "Unrelated change; see issue #123 in a different project."
    fake_gh.prs[0]["isCrossRepository"] = True

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert result.data["merged_pr_referenced_issue_numbers"] == []
    assert result.data["merged_pr_closed_issue_numbers"] == []
    assert result.data["merged_pr_flagged_issue_numbers"] == []
    assert 123 not in fake_gh.closed_issues
    assert (123, "agent:human-needed") not in fake_gh.labels_added


def test_dispatch_skips_merged_pr_list_query_when_no_ready_issues(tmp_path: Path) -> None:
    class FakeGitHubCountingMergedPrCalls(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.merged_pr_list_calls = 0
            self.issues = []

        def merged_pr_list(self):
            self.merged_pr_list_calls += 1
            return super().merged_pr_list()

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubCountingMergedPrCalls()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert fake_gh.merged_pr_list_calls == 0


def test_dispatch_still_queries_merged_pr_list_when_ready_issues_exist(tmp_path: Path) -> None:
    class FakeGitHubCountingMergedPrCalls(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.merged_pr_list_calls = 0

        def merged_pr_list(self):
            self.merged_pr_list_calls += 1
            return super().merged_pr_list()

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubCountingMergedPrCalls()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert fake_gh.merged_pr_list_calls == 1


def test_dispatch_skips_ready_issue_with_merged_pr_reference(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["title"] = "fix(scope): reap sidecar files on session exit (issue #123)"
    fake_gh.prs[0]["body"] = "This PR addresses issue #123."
    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["merged_pr_referenced_issue_numbers"] == [123]
    assert result.data["merged_pr_closed_issue_numbers"] == [123]
    assert result.data["merged_pr_flagged_issue_numbers"] == []
    assert 123 in fake_gh.closed_issues
    assert (123, "agent:done") in fake_gh.labels_added
    assert (123, "agent:queued") not in fake_gh.labels_added
    assert (123, "agent:in-progress") not in fake_gh.labels_added
    prompt_path = tmp_path / ".var" / "charlie-work" / "issues" / "issue-123" / "worker-prompt.md"
    assert not prompt_path.exists()


def test_dispatch_flags_but_does_not_close_ready_issue_with_bare_mention(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    assert fake_gh.prs[0]["isCrossRepository"] is False

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["merged_pr_referenced_issue_numbers"] == [123]
    assert result.data["merged_pr_closed_issue_numbers"] == []
    assert result.data["merged_pr_flagged_issue_numbers"] == [123]
    assert 123 not in fake_gh.closed_issues
    assert (123, "agent:human-needed") in fake_gh.labels_added
    assert (123, "agent:done") not in fake_gh.labels_added
    assert (123, "agent:queued") not in fake_gh.labels_added
    assert (123, "agent:in-progress") not in fake_gh.labels_added
    assert fake_gh.issue_view(123)["state"] == "OPEN"


def test_dispatch_merged_pr_mention_flag_is_one_shot(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    human_needed = config.labels.human_needed
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    assert fake_gh.prs[0]["isCrossRepository"] is False

    result1 = app.dispatch(limit=1)
    assert result1.ok is True
    assert result1.data["merged_pr_flagged_issue_numbers"] == [123]
    assert (123, human_needed) in fake_gh.labels_added
    state1 = load_state(paths.state_file)
    assert state1["issues"]["123"].get("merged_pr_mention_flagged_at") is not None
    flagged_events_1 = [
        e
        for e in state1.get("events", [])
        if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert len(flagged_events_1) == 1
    assert flagged_events_1[0]["payload"]["issue_numbers"] == [123]
    human_needed_adds_after_pass1 = fake_gh.labels_added.count((123, human_needed))

    result2 = app.dispatch(limit=1)
    assert result2.ok is True
    assert result2.data["merged_pr_flagged_issue_numbers"] == []
    assert fake_gh.labels_added.count((123, human_needed)) == human_needed_adds_after_pass1
    state2 = load_state(paths.state_file)
    flagged_events_2 = [
        e
        for e in state2.get("events", [])
        if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert len(flagged_events_2) == 1

    fake_gh.labels_removed.append((123, human_needed))
    fake_gh.labels_added.clear()
    result3 = app.dispatch(limit=1)
    assert result3.ok is True
    assert result3.data["merged_pr_flagged_issue_numbers"] == []
    assert (123, human_needed) not in fake_gh.labels_added
    state3 = load_state(paths.state_file)
    flagged_events_3 = [
        e
        for e in state3.get("events", [])
        if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert len(flagged_events_3) == 1


def test_dispatch_merged_pr_mention_flag_skips_dedup_marker_on_partial_failure(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    human_needed = config.labels.human_needed

    class LabelFailMentionGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.fail_add = True

        def add_issue_label(self, number: int, label: str) -> bool:
            if label == human_needed and self.fail_add:
                return False
            return super().add_issue_label(number, label)

    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailMentionGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."

    result = app.dispatch(limit=1)
    assert result.ok is True

    assert (123, human_needed) not in fake_gh.labels_added

    state = load_state(paths.state_file)
    issue_entry = state["issues"].get("123", {})
    assert issue_entry.get("merged_pr_mention_flagged_at") is None

    flagged_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert flagged_events == []

    fake_gh.fail_add = False
    result2 = app.dispatch(limit=1)
    assert result2.ok is True
    assert result2.data["merged_pr_flagged_issue_numbers"] == [123]
    assert (123, human_needed) in fake_gh.labels_added

    state2 = load_state(paths.state_file)
    assert state2["issues"]["123"].get("merged_pr_mention_flagged_at") is not None
    flagged_events_2 = [
        e
        for e in state2.get("events", [])
        if e.get("kind") == "dispatch_merged_pr_mention_flagged"
    ]
    assert len(flagged_events_2) == 1
    assert flagged_events_2[0]["payload"]["issue_numbers"] == [123]


def test_dispatch_merged_pr_mention_rearmed_re_enters_dispatch(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    human_needed = config.labels.human_needed

    class LabelMutatingFakeGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            super().add_issue_label(number, label)
            for issue in self.issues:
                if issue["number"] != number:
                    continue
                names = {item.get("name") for item in issue["labels"]}
                if label not in names:
                    issue["labels"].append({"name": label})
                break
            return True

        def remove_issue_label(self, number: int, label: str) -> bool:
            super().remove_issue_label(number, label)
            for issue in self.issues:
                if issue["number"] == number:
                    issue["labels"] = [
                        item for item in issue["labels"] if item.get("name") != label
                    ]
                    break
            return True

    fake_gh = LabelMutatingFakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."
    assert fake_gh.prs[0]["isCrossRepository"] is False

    result1 = app.dispatch(limit=1)
    assert result1.ok is True
    assert result1.data["merged_pr_flagged_issue_numbers"] == [123]
    assert result1.data["merged_pr_mention_rearmed_issue_numbers"] == []
    assert result1.data["selected_count"] == 0
    assert (123, human_needed) in fake_gh.labels_added
    state1 = load_state(paths.state_file)
    assert state1["issues"]["123"].get("merged_pr_mention_flagged_at") is not None
    assert state1["issues"]["123"].get("mention_rearmed_at") is None

    assert fake_gh.remove_issue_label(123, human_needed)

    result2 = app.dispatch(limit=1)
    assert result2.ok is True
    assert result2.data["merged_pr_flagged_issue_numbers"] == []
    assert result2.data["merged_pr_mention_rearmed_issue_numbers"] == [123]
    assert result2.data["selected_count"] == 1
    assert 123 in [s["issue_number"] for s in result2.data["sessions"]]
    state2 = load_state(paths.state_file)
    assert state2["issues"]["123"].get("mention_rearmed_at") is not None
    rearmed_events = [
        e
        for e in state2.get("events", [])
        if e.get("kind") == "dispatch_merged_pr_mention_rearmed"
    ]
    assert len(rearmed_events) == 1
    assert rearmed_events[0]["payload"]["issue_numbers"] == [123]

    result3 = app.dispatch(limit=1)
    assert result3.ok is True
    state3 = load_state(paths.state_file)
    assert state3["issues"]["123"].get("mention_rearmed_at") is not None
    rearmed_events_3 = [
        e
        for e in state3.get("events", [])
        if e.get("kind") == "dispatch_merged_pr_mention_rearmed"
    ]
    assert len(rearmed_events_3) == 1


def test_dispatch_merged_pr_mention_still_carries_human_needed_stays_excluded(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class LabelMutatingFakeGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            super().add_issue_label(number, label)
            for issue in self.issues:
                if issue["number"] != number:
                    continue
                names = {item.get("name") for item in issue["labels"]}
                if label not in names:
                    issue["labels"].append({"name": label})
                break
            return True

    fake_gh = LabelMutatingFakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."

    result1 = app.dispatch(limit=1)
    assert result1.data["merged_pr_flagged_issue_numbers"] == [123]
    assert result1.data["selected_count"] == 0

    result2 = app.dispatch(limit=1)
    assert result2.ok is True
    assert result2.data["merged_pr_flagged_issue_numbers"] == []
    assert result2.data["merged_pr_mention_rearmed_issue_numbers"] == []
    assert result2.data["selected_count"] == 0
    state2 = load_state(paths.state_file)
    assert state2["issues"]["123"].get("mention_rearmed_at") is None


def test_dispatch_merged_pr_mention_never_flagged_stays_excluded(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    fake_gh.prs[0]["state"] = "MERGED"
    fake_gh.prs[0]["headRefName"] = "cleanup-unrelated-branch"
    fake_gh.prs[0]["title"] = "chore: unrelated cleanup"
    fake_gh.prs[0]["body"] = "While in the area, this also happens to fix issue #123."

    result = app.dispatch(limit=1)
    assert result.ok is True
    assert result.data["merged_pr_flagged_issue_numbers"] == [123]
    assert result.data["merged_pr_mention_rearmed_issue_numbers"] == []
    assert result.data["selected_count"] == 0
    state = load_state(paths.state_file)
    assert state["issues"]["123"].get("mention_rearmed_at") is None


def test_dispatch_defers_when_merged_pr_list_raises_on_direct_fallback(
    tmp_path: Path,
) -> None:
    class FakeGitHubFailingMergedList(FakeGitHub):
        def merged_pr_list(self):
            raise github_module.GitHubError("merged_pr_list: unusable response")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubFailingMergedList()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["deferred_reason"] == "github_error"
    assert "unusable response" in result.data["github_error"]


def test_dispatch_defers_when_merged_pr_list_raises_on_finalize_reraise(
    tmp_path: Path,
) -> None:
    class FakeGitHubFailingMergedList(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues = [
                {
                    "number": 200,
                    "title": "Closed ready issue",
                    "url": "https://example.test/issues/200",
                    "body": "Already done",
                    "labels": [{"name": "automated-ready"}],
                    "state": "CLOSED",
                },
                {
                    "number": 201,
                    "title": "Open ready issue",
                    "url": "https://example.test/issues/201",
                    "body": "Needs work",
                    "labels": [{"name": "automated-ready"}],
                    "state": "OPEN",
                },
            ]

        def merged_pr_list(self):
            raise github_module.GitHubError("merged_pr_list: unusable response")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHubFailingMergedList()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 0
    assert result.data["deferred_reason"] == "github_error"
    assert "unusable response" in result.data["github_error"]
