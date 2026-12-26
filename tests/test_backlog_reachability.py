from __future__ import annotations

from pathlib import Path
from typing import Any

from _fakes_github_ops import op_failed

from charlie_work import cli
from charlie_work.config import OrchestratorConfig
from charlie_work.workflow import (
    _MergedPRListOutcome,
    classify_backlog_reachability,
    resolve_dispatch_mention_coverage,
)


class FakeGh:
    def __init__(
        self,
        issues: list[dict[str, Any]],
        *,
        open_blockers: set[int] | None = None,
        dependencies: dict[int, list[int]] | None = None,
    ) -> None:
        self._issues = issues
        self.calls: list[dict[str, Any]] = []
        self._list_cache: dict[tuple[str, Any], Any] = {}
        for number, deps in (dependencies or {}).items():
            self._list_cache[("issue_dependencies", number)] = deps
        self._open_blockers = open_blockers or set()

    def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]:
        self.calls.append({"labels": labels, "state": state})
        return list(self._issues)

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
        return {n for n in issue_numbers if n in self._open_blockers}

    def issue_blocked_by(self, issue_number: int):
        return op_failed("dependencies unavailable")


def _issue(number: int, names: set[str], body: str = "") -> dict[str, Any]:
    return {"number": number, "labels": [{"name": n} for n in names], "body": body}


def test_empty_fetch_reports_not_observed_not_empty_backlog() -> None:
    gh = FakeGh([])
    config = OrchestratorConfig()

    result = classify_backlog_reachability(gh, config)

    assert result["observed"] is False
    assert result["dispatchable"] == 0
    assert result["open_total"] == 0
    assert result["consistent"] is None

    rendered = cli._render_backlog_reachability(result)
    assert rendered == "  [backlog not observed]"
    assert "0 open" not in rendered
    assert "healthy" not in rendered.lower()
    assert rendered.isascii()


def test_exclusion_arms_bin_independently_in_precedence_order() -> None:
    config = OrchestratorConfig()
    labels = config.labels

    assert labels.human_needed in labels.terminal
    assert labels.human_needed not in labels.active
    assert labels.in_progress in labels.active
    assert labels.in_progress not in labels.terminal

    issue_missing_ready = _issue(1, set())
    issue_terminal = _issue(2, {labels.ready, labels.human_needed})
    issue_active = _issue(3, {labels.ready, labels.in_progress})
    issue_claimed = _issue(4, {labels.ready})
    issue_dispatchable = _issue(5, {labels.ready})

    gh = FakeGh(
        [
            issue_missing_ready,
            issue_terminal,
            issue_active,
            issue_claimed,
            issue_dispatchable,
        ]
    )

    result = classify_backlog_reachability(gh, config, operator_claimed={4})

    assert result["observed"] is True
    assert result["open_total"] == 5
    assert result["missing_ready"] == 1
    assert result["terminal_label"] == 1
    assert result["active_label"] == 1
    assert result["operator_claimed"] == 1
    assert result["dispatchable"] == 1
    assert (
        result["missing_ready"]
        + result["terminal_label"]
        + result["active_label"]
        + result["operator_claimed"]
        + result["blocked_by_open_dependency"]
        + result["mention_covered_awaiting_operator"]
        + result["dispatchable"]
        == result["open_total"]
    )

    examples = result["unreachable_examples"]
    assert examples["missing_ready"] == [1]
    assert examples["terminal_label"] == [2]
    assert examples["active_label"] == [3]
    assert examples["operator_claimed"] == [4]
    assert "dispatchable" not in examples


def test_terminal_label_takes_precedence_over_active_when_both_present() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issue = _issue(7, {labels.ready, labels.human_needed, labels.in_progress})
    gh = FakeGh([issue])

    result = classify_backlog_reachability(gh, config)

    assert result["terminal_label"] == 1
    assert result["active_label"] == 0


def test_operator_claimed_only_applies_after_terminal_and_active_checks() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issue = _issue(9, {labels.ready, labels.human_needed})
    gh = FakeGh([issue])

    result = classify_backlog_reachability(gh, config, operator_claimed={9})

    assert result["terminal_label"] == 1
    assert result["operator_claimed"] == 0


def test_ready_open_count_consistent_when_unfiltered_list_is_a_superset() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [
        _issue(1, {labels.ready}),
        _issue(2, {labels.ready}),
        _issue(3, set()),
    ]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, ready_open_count=2)

    assert result["consistent"] is True


def test_ready_open_count_inconsistent_when_unfiltered_list_is_missing_issues() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, ready_open_count=5)

    assert result["consistent"] is False


def test_ready_open_count_omitted_leaves_consistent_unrun() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    gh = FakeGh([_issue(1, {labels.ready})])

    result = classify_backlog_reachability(gh, config)

    assert result["observed"] is True
    assert result["consistent"] is None


def test_renderer_silent_when_dispatchable_present() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1, {labels.ready}), _issue(2, set())]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)
    assert result["dispatchable"] == 1
    assert result["consistent"] is None

    rendered = cli._render_backlog_reachability(result)
    assert rendered == ""


def test_renderer_silent_when_consistent_true_and_dispatchable_present() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1, {labels.ready}), _issue(2, set())]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, ready_open_count=1)
    assert result["consistent"] is True
    assert result["dispatchable"] == 1

    assert cli._render_backlog_reachability(result) == ""


def test_renderer_silent_for_consistent_none_even_with_dispatchable() -> None:
    reachability = {
        "observed": True,
        "consistent": None,
        "open_total": 3,
        "dispatchable": 2,
        "missing_ready": 1,
        "terminal_label": 0,
        "active_label": 0,
        "operator_claimed": 0,
        "unreachable_examples": {},
    }

    assert cli._render_backlog_reachability(reachability) == ""


def test_renderer_fires_when_open_total_positive_and_dispatchable_zero() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [
        _issue(1, set()),
        _issue(2, {labels.ready, labels.human_needed}),
    ]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)
    assert result["open_total"] == 2
    assert result["dispatchable"] == 0

    rendered = cli._render_backlog_reachability(result)
    assert rendered != ""
    assert "2 open" in rendered
    assert "0 dispatchable" in rendered
    assert "missing_ready=1" in rendered
    assert "terminal_label=1" in rendered
    assert rendered.isascii()


def test_renderer_reports_inconsistent_backlog_fetch() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, ready_open_count=99)
    assert result["consistent"] is False

    rendered = cli._render_backlog_reachability(result)
    assert "INCONSISTENT" in rendered
    assert rendered.isascii()


def test_all_renderer_outputs_are_ascii() -> None:
    config = OrchestratorConfig()
    labels = config.labels

    not_observed = cli._render_backlog_reachability({"observed": False})
    healthy = cli._render_backlog_reachability(
        classify_backlog_reachability(FakeGh([_issue(1, {labels.ready})]), config)
    )
    unreachable = cli._render_backlog_reachability(
        classify_backlog_reachability(FakeGh([_issue(1, set())]), config)
    )
    not_a_dict = cli._render_backlog_reachability(None)

    for rendered in (not_observed, healthy, unreachable, not_a_dict):
        assert rendered.isascii()


def test_unreachable_examples_capped_at_five_and_sorted() -> None:
    config = OrchestratorConfig()
    numbers_in_order = [30, 10, 50, 20, 40, 60, 5]
    issues = [_issue(n, set()) for n in numbers_in_order]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)

    assert result["missing_ready"] == 7
    examples = result["unreachable_examples"]["missing_ready"]
    assert len(examples) == 5
    assert examples == sorted(examples)
    assert examples == [10, 20, 30, 40, 50]
    assert 60 not in examples
    assert 5 not in examples


def test_issue_without_number_is_binned_as_unidentified_not_dropped() -> None:
    config = OrchestratorConfig()
    gh = FakeGh(
        [
            _issue(1, {config.labels.ready}),
            {"labels": [{"name": config.labels.ready}]},
            {"number": None, "labels": []},
        ]
    )

    result = classify_backlog_reachability(gh, config)  # type: ignore[arg-type]

    assert result["unidentified"] == 2
    assert result["dispatchable"] == 1
    binned = sum(
        int(result[reason])
        for reason in (
            "missing_ready",
            "terminal_label",
            "active_label",
            "operator_claimed",
            "blocked_by_open_dependency",
            "mention_covered_awaiting_operator",
            "unidentified",
            "dispatchable",
        )
    )
    assert binned == result["open_total"] == 3
    assert all(n is not None for names in result["unreachable_examples"].values() for n in names)


def test_renderer_names_unidentified_and_never_fires_with_empty_reasons() -> None:
    config = OrchestratorConfig()
    gh = FakeGh([{"labels": []}, {"number": None, "labels": []}])

    result = classify_backlog_reachability(gh, config)  # type: ignore[arg-type]
    rendered = cli._render_backlog_reachability(result)

    assert result["open_total"] == 2
    assert result["unidentified"] == 2
    assert "0 dispatchable" in rendered
    assert "unidentified=2" in rendered
    assert "()" not in rendered
    assert "no reason recorded" not in rendered
    assert rendered.isascii()


def test_dependency_blocked_issue_bins_as_blocked_not_dispatchable() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [
        _issue(887, {labels.ready}, body="Blocked by #886"),
        _issue(888, {labels.ready}, body="Blocked by #886"),
    ]
    gh = FakeGh(issues, open_blockers={886})

    result = classify_backlog_reachability(gh, config)

    assert result["observed"] is True
    assert result["open_total"] == 2
    assert result["dispatchable"] == 0
    assert result["blocked_by_open_dependency"] == 2
    assert result["unreachable_examples"]["blocked_by_open_dependency"] == [887, 888]
    assert (
        result["missing_ready"]
        + result["terminal_label"]
        + result["active_label"]
        + result["operator_claimed"]
        + result["blocked_by_open_dependency"]
        + result["mention_covered_awaiting_operator"]
        + result["dispatchable"]
        == result["open_total"]
    )


def test_closed_blocker_issue_still_dispatchable() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(900, {labels.ready}, body="Blocked by #886")]
    gh = FakeGh(issues, open_blockers=set())

    result = classify_backlog_reachability(gh, config)

    assert result["dispatchable"] == 1
    assert result["blocked_by_open_dependency"] == 0


def test_mixed_blocked_and_unblocked_ready_issues() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [
        _issue(887, {labels.ready}, body="Blocked by #886"),
        _issue(950, {labels.ready}),
    ]
    gh = FakeGh(issues, open_blockers={886})

    result = classify_backlog_reachability(gh, config)

    assert result["dispatchable"] == 1
    assert result["blocked_by_open_dependency"] == 1
    assert result["unreachable_examples"]["blocked_by_open_dependency"] == [887]


def test_github_native_dependency_also_blocks() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(960, {labels.ready})]
    gh = FakeGh(issues, open_blockers={886}, dependencies={960: [886]})

    result = classify_backlog_reachability(gh, config)

    assert result["dispatchable"] == 0
    assert result["blocked_by_open_dependency"] == 1


def test_renderer_names_blocked_by_open_dependency() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [
        _issue(887, {labels.ready}, body="Blocked by #886"),
        _issue(888, {labels.ready}, body="Blocked by #886"),
    ]
    gh = FakeGh(issues, open_blockers={886})

    result = classify_backlog_reachability(gh, config)
    rendered = cli._render_backlog_reachability(result)

    assert "0 dispatchable" in rendered
    assert "blocked_by_open_dependency=2" in rendered
    assert rendered.isascii()


def test_mention_covered_issue_bins_as_covered_not_dispatchable() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1059, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, mention_covered={1059: [2043]})

    assert result["observed"] is True
    assert result["open_total"] == 1
    assert result["dispatchable"] == 0
    assert result["mention_covered_awaiting_operator"] == 1
    assert result["unreachable_examples"]["mention_covered_awaiting_operator"] == [1059]
    assert result["mention_covered_prs"] == {1059: [2043]}
    assert (
        result["missing_ready"]
        + result["terminal_label"]
        + result["active_label"]
        + result["operator_claimed"]
        + result["blocked_by_open_dependency"]
        + result["mention_covered_awaiting_operator"]
        + result["dispatchable"]
        == result["open_total"]
    )


def test_mention_covered_issue_with_exclusion_lifted_classifies_dispatchable() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1059, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, mention_covered={})

    assert result["dispatchable"] == 1
    assert result["mention_covered_awaiting_operator"] == 0
    assert result["mention_covered_prs"] == {}


def test_mention_covered_takes_precedence_over_dependency_gate() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1059, {labels.ready}, body="Blocked by #886")]
    gh = FakeGh(issues, open_blockers={886})

    result = classify_backlog_reachability(gh, config, mention_covered={1059: [2043]})

    assert result["mention_covered_awaiting_operator"] == 1
    assert result["blocked_by_open_dependency"] == 0
    assert result["dispatchable"] == 0
    assert result["mention_covered_prs"] == {1059: [2043]}
    assert (
        result["missing_ready"]
        + result["terminal_label"]
        + result["active_label"]
        + result["operator_claimed"]
        + result["blocked_by_open_dependency"]
        + result["mention_covered_awaiting_operator"]
        + result["dispatchable"]
        == result["open_total"]
    )


def test_mention_covered_does_not_apply_to_non_ready_issue() -> None:
    config = OrchestratorConfig()
    issues = [_issue(1059, set())]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, mention_covered={1059: [2043]})

    assert result["missing_ready"] == 1
    assert result["mention_covered_awaiting_operator"] == 0
    assert result["dispatchable"] == 0


def test_mention_covered_prs_names_multiple_prs() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1059, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, mention_covered={1059: [2043, 2040]})

    assert result["mention_covered_awaiting_operator"] == 1
    assert result["mention_covered_prs"] == {1059: [2040, 2043]}


def test_renderer_names_mention_covered_awaiting_operator() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1059, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config, mention_covered={1059: [2043]})
    rendered = cli._render_backlog_reachability(result)

    assert "0 dispatchable" in rendered
    assert "mention_covered_awaiting_operator=1" in rendered
    assert rendered.isascii()


def test_mention_covered_none_defaults_to_empty_no_coverage() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [_issue(1059, {labels.ready})]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)

    assert result["dispatchable"] == 1
    assert result["mention_covered_awaiting_operator"] == 0
    assert result["mention_covered_prs"] == {}


def test_status_reports_mention_covered_issue_in_backlog_reachability(
    tmp_path: Path,
) -> None:
    from _fakes_github import FakeGitHub
    from charlie_work.paths import runtime_paths
    from charlie_work.workflow import OrchestratorApp

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.issues = [
        {
            "number": 1059,
            "title": "Mentioned by a merged PR",
            "url": "https://example.test/issues/1059",
            "body": "",
            "labels": [{"name": config.labels.ready}],
            "state": "OPEN",
        }
    ]
    fake_gh.prs = [
        {
            "number": 2043,
            "title": "Refactor search index",
            "url": "https://example.test/pull/2043",
            "headRefName": "feature/search-refactor",
            "baseRefName": "main",
            "headRefOid": "sha-2043",
            "body": "See issue #1059 for the original bug report.",
            "labels": [],
            "isCrossRepository": False,
            "state": "MERGED",
        }
    ]
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.status()

    assert result.ok is True
    reachability = result.data["backlog_reachability"]
    assert reachability["mention_covered_awaiting_operator"] == 1
    assert reachability["dispatchable"] == 0
    assert reachability["mention_covered_prs"] == {1059: [2043]}


class _StubApp:
    def __init__(self, state_file: Path, mention_only: set[int]) -> None:
        self.paths = type("Paths", (), {"state_file": state_file})()
        self._mention_only = mention_only

    def _merged_pr_referenced_issue_numbers(
        self, issues: list[dict[str, Any]], merged_prs: list[dict[str, Any]]
    ) -> tuple[
        set[int],
        set[int],
        set[int],
        dict[int, list[int]],
        dict[int, list[dict[str, Any]]],
    ]:
        mention_pr_numbers_by_issue: dict[int, list[int]] = {}
        for pr in merged_prs:
            if str(pr.get("state") or "").upper() != "MERGED":
                continue
            pr_number = int(pr["number"])
            for issue_number in self._mention_only:
                mention_pr_numbers_by_issue.setdefault(issue_number, []).append(pr_number)
        mention_pr_numbers_by_issue = {
            k: sorted(v) for k, v in sorted(mention_pr_numbers_by_issue.items())
        }
        return set(), set(self._mention_only), set(), mention_pr_numbers_by_issue, {}

    def _mention_rearmed_issue_numbers(
        self,
        mention_only: set[int],
        issues: list[dict[str, Any]],
        state: dict[str, Any],
        already_flagged: set[int],
    ) -> tuple[set[int], list[int]]:
        return set(), []


def _merged_pr(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "state": "MERGED",
        "isCrossRepository": False,
        "headRefName": f"feature/pr-{number}",
        "title": f"PR {number}",
        "body": "",
    }


class _FakeGhWithMergedPrs:
    def __init__(self, merged_prs: list[dict[str, Any]]) -> None:
        self._merged_prs = merged_prs

    def merged_pr_list(self) -> list[dict[str, Any]]:
        return list(self._merged_prs)


class _FakeGhRaisingOnMergedPrList:
    def merged_pr_list(self) -> list[dict[str, Any]]:
        from charlie_work.github import GitHubError

        raise GitHubError("simulated transient error")


def test_resolve_dispatch_mention_coverage_reuses_already_fetched_outcome(
    tmp_path: Path,
) -> None:
    issues = [{"number": 1059, "labels": [{"name": "automated-ready"}], "body": ""}]
    merged_prs = [_merged_pr(2043)]
    app = _StubApp(tmp_path / "state.json", mention_only={1059})
    outcome = _MergedPRListOutcome(merged_prs, called=True)

    mention_covered, fetched = resolve_dispatch_mention_coverage(
        issues, outcome, _FakeGhWithMergedPrs([]), app
    )

    assert mention_covered == {1059: [2043]}
    assert fetched is None


def test_resolve_dispatch_mention_coverage_fresh_fetch_when_not_called(
    tmp_path: Path,
) -> None:
    issues = [{"number": 1059, "labels": [{"name": "automated-ready"}], "body": ""}]
    merged_prs = [_merged_pr(2043)]
    app = _StubApp(tmp_path / "state.json", mention_only={1059})
    outcome = _MergedPRListOutcome(called=False)
    gh = _FakeGhWithMergedPrs(merged_prs)

    mention_covered, fetched = resolve_dispatch_mention_coverage(issues, outcome, gh, app)

    assert mention_covered == {1059: [2043]}
    assert fetched == merged_prs


def test_resolve_dispatch_mention_coverage_fail_open_on_github_error(
    tmp_path: Path,
) -> None:
    issues = [{"number": 1059, "labels": [{"name": "automated-ready"}], "body": ""}]
    app = _StubApp(tmp_path / "state.json", mention_only={1059})
    outcome = _MergedPRListOutcome(called=False)

    mention_covered, fetched = resolve_dispatch_mention_coverage(
        issues, outcome, _FakeGhRaisingOnMergedPrList(), app
    )

    assert mention_covered == {}
    assert fetched is None


def test_resolve_dispatch_mention_coverage_empty_issues_skips_fetch(
    tmp_path: Path,
) -> None:
    app = _StubApp(tmp_path / "state.json", mention_only=set())
    outcome = _MergedPRListOutcome(called=False)

    mention_covered, fetched = resolve_dispatch_mention_coverage(
        [], outcome, _FakeGhWithMergedPrs([_merged_pr(2043)]), app
    )

    assert mention_covered == {}
    assert fetched is None
