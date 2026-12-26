from __future__ import annotations

from typing import Any

from _fakes_github_ops import op_failed

from charlie_work import cli
from charlie_work.backlog_reachability import classify_backlog_reachability
from charlie_work.config import HeartbeatConfig, OrchestratorConfig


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


def test_parked_label_without_ready_bins_as_parked_unready() -> None:
    config = OrchestratorConfig()
    issues = [
        _issue(1, {"blocked"}),
        _issue(2, {"human-action"}),
        _issue(3, {"needs-design"}),
    ]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)

    assert result["parked_unready"] == 3
    assert result["missing_ready"] == 0
    assert result["dispatchable"] == 0
    assert result["unreachable_examples"]["parked_unready"] == [1, 2, 3]
    assert "missing_ready" not in result["unreachable_examples"]


def test_unlabeled_issue_still_bins_as_missing_ready() -> None:
    config = OrchestratorConfig()
    gh = FakeGh([_issue(1, set())])

    result = classify_backlog_reachability(gh, config)

    assert result["missing_ready"] == 1
    assert result["parked_unready"] == 0
    assert result["unreachable_examples"]["missing_ready"] == [1]


def test_parked_unready_bins_still_partition_open_total() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    issues = [
        _issue(1, {"blocked"}),
        _issue(2, set()),
        _issue(3, {labels.ready}),
    ]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)

    assert result["parked_unready"] == 1
    assert result["missing_ready"] == 1
    assert result["dispatchable"] == 1
    assert (
        result["missing_ready"]
        + result["parked_unready"]
        + result["terminal_label"]
        + result["active_label"]
        + result["operator_claimed"]
        + result["blocked_by_open_dependency"]
        + result["mention_covered_awaiting_operator"]
        + result["unidentified"]
        + result["dispatchable"]
        == result["open_total"]
    )


def test_parked_taxonomy_comes_from_config_not_a_hardcoded_list() -> None:
    config = OrchestratorConfig(
        heartbeat=HeartbeatConfig(stale_mention_parked_labels=("custom-park",))
    )
    issues = [
        _issue(1, {"custom-park"}),
        _issue(2, {"blocked"}),
    ]
    gh = FakeGh(issues)

    result = classify_backlog_reachability(gh, config)

    assert result["parked_unready"] == 1
    assert result["missing_ready"] == 1
    assert result["unreachable_examples"]["parked_unready"] == [1]
    assert result["unreachable_examples"]["missing_ready"] == [2]


def test_parked_check_only_fires_when_ready_label_is_absent() -> None:
    config = OrchestratorConfig()
    labels = config.labels
    gh = FakeGh([_issue(1, {labels.ready, "blocked"})])

    result = classify_backlog_reachability(gh, config)

    assert result["dispatchable"] == 1
    assert result["parked_unready"] == 0
    assert result["missing_ready"] == 0


def test_renderer_names_parked_unready_separately_from_missing_ready() -> None:
    config = OrchestratorConfig()
    gh = FakeGh([_issue(1, {"blocked"}), _issue(2, set())])

    result = classify_backlog_reachability(gh, config)
    rendered = cli._render_backlog_reachability(result)

    assert "0 dispatchable" in rendered
    assert "missing_ready=1" in rendered
    assert "parked_unready=1" in rendered
    assert rendered.isascii()
