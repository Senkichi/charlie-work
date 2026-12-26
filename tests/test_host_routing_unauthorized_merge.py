from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import _arm_unauthorized_merge_tripwire, _merged_worker_pr

from charlie_work.config import OrchestratorConfig
from charlie_work.github import GitHubError
from charlie_work.instrumentation import query_events
from charlie_work.orchestration.state_unauthorized_merge import (
    UNAUTHORIZED_MERGE_FOREIGN_KEY,
)
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import (
    UNAUTHORIZED_MERGE_DETECTED_KEY,
    OrchestratorApp,
)

_PR = 103
_ISSUE = 102
_KIND = "unauthorized_merge_detected"
_FOREIGN_KIND = "unauthorized_merge_foreign_dropped"


class _SpyGitHub(FakeGitHub):
    def __init__(
        self,
        *,
        fail_issue_view: bool = False,
        issue_list_window: set[int] | None = None,
        view_overrides: dict[int, Any] | None = None,
    ) -> None:
        super().__init__()
        self.fail_issue_view = fail_issue_view
        self.issue_list_window = issue_list_window
        self.view_overrides = view_overrides or {}
        self.issue_view_calls: list[int] = []
        self.issue_list_states: list[Any] = []

    def issue_view(self, number: int):
        self.issue_view_calls.append(number)
        if number in self.view_overrides:
            return self.view_overrides[number]
        if self.fail_issue_view:
            raise GitHubError("gh unavailable")
        return super().issue_view(number)

    def issue_list(self, labels=None, state=None):
        self.issue_list_states.append(state)
        issues = super().issue_list(labels, state)
        if self.issue_list_window is not None:
            return [issue for issue in issues if issue.get("number") in self.issue_list_window]
        return issues


def _config(host: str | None, *, default_host: bool = True) -> OrchestratorConfig:
    base = OrchestratorConfig()
    return replace(base, dispatch=replace(base.dispatch, host=host, default_host=default_host))


def _issue(number: int, labels: set[str], *, state: str = "CLOSED") -> dict[str, Any]:
    return {
        "number": number,
        "title": f"issue {number}",
        "url": f"https://example.test/issues/{number}",
        "body": "",
        "labels": [{"name": name} for name in sorted(labels)],
        "state": state,
    }


def _app(
    tmp_path: Path,
    config: OrchestratorConfig,
    gh: FakeGitHub,
    issues: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> tuple[OrchestratorApp, Any]:
    gh.issues = issues
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)
    return OrchestratorApp(tmp_path, paths, config, gh, dry_run=dry_run), paths


def _recorded(paths: Any) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    state = load_state(paths.state_file)
    record = state.get(UNAUTHORIZED_MERGE_DETECTED_KEY) or {}
    ring = [e for e in state.get("events", []) if e["kind"] == _KIND]
    return list(record), ring, query_events(paths.state_file, kind=_KIND)


def _foreign_record(paths: Any) -> dict[str, Any]:
    state = load_state(paths.state_file)
    record = state.get(UNAUTHORIZED_MERGE_FOREIGN_KEY)
    return record if isinstance(record, dict) else {}


@pytest.mark.parametrize(
    ("host", "default_host", "issue_labels", "case"),
    [
        ("workstation", True, {"host:macbook"}, "default host, issue labelled for the Mac"),
        ("macbook", False, {"host:workstation"}, "Mac, issue labelled for the workstation"),
        ("macbook", False, set(), "non-default host, unlabelled issue belongs to the default"),
    ],
)
def test_merge_of_another_hosts_issue_is_not_reported(
    tmp_path: Path, host: str, default_host: bool, issue_labels: set[str], case: str
) -> None:
    gh = _SpyGitHub()
    app, paths = _app(
        tmp_path, _config(host, default_host=default_host), gh, [_issue(_ISSUE, issue_labels)]
    )

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert detected == [], case
    assert gh.issue_view_calls == [_ISSUE], f"the proof is the per-issue read ({case})"
    assert gh.issue_list_states == [], f"the capped list is never read ({case})"
    state_keys, ring, db_rows = _recorded(paths)
    assert state_keys == [], f"no state entry expected ({case})"
    assert ring == [] and db_rows == [], f"no {_KIND} event expected ({case})"


@pytest.mark.parametrize(
    ("host", "default_host", "issue_labels"),
    [
        ("workstation", True, {"host:workstation"}),
        ("workstation", True, set()),
        ("macbook", False, {"host:macbook"}),
    ],
)
def test_merge_of_a_locally_owned_issue_without_a_decision_is_still_reported(
    tmp_path: Path, host: str, default_host: bool, issue_labels: set[str]
) -> None:
    config = _config(host, default_host=default_host)
    gh = _SpyGitHub()
    app, paths = _app(tmp_path, config, gh, [_issue(_ISSUE, issue_labels)])

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert [(d["pr"], d["issue"], d["decision"]) for d in detected] == [(_PR, _ISSUE, "missing")]
    state_keys, ring, db_rows = _recorded(paths)
    assert state_keys == [str(_PR)]
    assert len(ring) == 1 and len(db_rows) == 1


def test_foreign_issue_outside_the_capped_issue_list_window_is_still_dropped(
    tmp_path: Path,
) -> None:
    gh = _SpyGitHub(issue_list_window={7})
    app, _ = _app(tmp_path, _config("workstation"), gh, [_issue(_ISSUE, {"host:macbook"})])
    assert _ISSUE not in gh.issue_list_window, "the capped window must not see the issue"

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert detected == []
    assert gh.issue_view_calls == [_ISSUE]


@pytest.mark.parametrize(
    ("host", "default_host", "issue_labels", "expected_prs", "case"),
    [
        (
            "workstation",
            True,
            {"host:macbook", "host:workstation"},
            [_PR],
            "two host labels: the issue belongs to neither host, so it stays reported",
        ),
        (
            "macbook",
            False,
            {"host:macbook", "host:workstation"},
            [_PR],
            "same contested issue seen from the other host",
        ),
        (
            "workstation",
            True,
            {"host:macbook"},
            [],
            "positive control: one foreign label is positive proof and drops",
        ),
    ],
)
def test_a_two_host_label_issue_keeps_the_finding_on_both_hosts(
    tmp_path: Path,
    host: str,
    default_host: bool,
    issue_labels: set[str],
    expected_prs: list[int],
    case: str,
) -> None:
    gh = _SpyGitHub()
    app, _ = _app(
        tmp_path, _config(host, default_host=default_host), gh, [_issue(_ISSUE, issue_labels)]
    )

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert [d["pr"] for d in detected] == expected_prs, case


def test_a_proven_foreign_pr_is_remembered_and_never_re_read(tmp_path: Path) -> None:
    config = _config("workstation")
    gh = _SpyGitHub()
    app, paths = _app(tmp_path, config, gh, [_issue(_ISSUE, {"host:macbook"})])
    merged = [_merged_worker_pr(_PR, _ISSUE, "sha-103")]

    assert app._detect_unauthorized_merges(merged) == []
    assert gh.issue_view_calls == [_ISSUE]
    record = _foreign_record(paths)
    assert set(record) == {str(_PR)}
    assert record[str(_PR)]["issue"] == _ISSUE
    assert record[str(_PR)]["proven_at"]

    assert app._detect_unauthorized_merges(merged) == []
    assert gh.issue_view_calls == [_ISSUE], "a remembered PR must not be re-read"

    gh2 = _SpyGitHub()
    gh2.issues = gh.issues
    app2 = OrchestratorApp(tmp_path, paths, config, gh2)
    assert app2._detect_unauthorized_merges(merged) == []
    assert gh2.issue_view_calls == [], "the durable record outlives the process"

    assert len(query_events(paths.state_file, kind=_FOREIGN_KIND)) == 1


def test_a_proven_foreign_pr_writes_nothing_in_dry_run(tmp_path: Path) -> None:
    gh = _SpyGitHub()
    app, paths = _app(
        tmp_path,
        _config("workstation"),
        gh,
        [_issue(_ISSUE, {"host:macbook"})],
        dry_run=True,
    )

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert detected == [], "the preview still drops a proven-foreign finding"
    assert gh.issue_view_calls == [_ISSUE], "the read still happens; only the write is gated"
    assert _foreign_record(paths) == {}, "dry-run must leave no durable foreign record"
    assert query_events(paths.state_file, kind=_FOREIGN_KIND) == []


def test_a_failed_proof_is_not_remembered(tmp_path: Path) -> None:
    gh = _SpyGitHub(fail_issue_view=True)
    app, paths = _app(tmp_path, _config("workstation"), gh, [_issue(_ISSUE, {"host:macbook"})])

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert [d["pr"] for d in detected] == [_PR]
    assert gh.issue_view_calls == [_ISSUE], "the read was attempted, then failed"
    assert _foreign_record(paths) == {}, "an unproven PR must not be durably exempted"
    assert _recorded(paths)[0] == [str(_PR)]

    gh.fail_issue_view = False
    assert app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")]) == []
    assert gh.issue_view_calls == [_ISSUE, _ISSUE]
    assert set(_foreign_record(paths)) == {str(_PR)}


def test_issue_view_returning_nothing_is_not_proven_foreign(tmp_path: Path) -> None:
    gh = _SpyGitHub()
    app, _ = _app(tmp_path, _config("workstation"), gh, [_issue(7, {"host:macbook"})])

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert [d["pr"] for d in detected] == [_PR]
    assert gh.issue_view_calls == [_ISSUE]


@pytest.mark.parametrize(
    ("view_payload", "case"),
    [
        (
            {},
            "the real clients' failure shape: issue_view coerces a failed read to {}",
        ),
        (
            {"number": _ISSUE + 900, "labels": [{"name": "host:workstation"}]},
            "a payload answering a different issue -- fails without the number guard",
        ),
        (
            {"number": _ISSUE},
            "the right number but no labels list -- fails without the labels guard",
        ),
    ],
)
def test_an_unproven_issue_view_payload_keeps_the_finding(
    tmp_path: Path, view_payload: dict[str, Any], case: str
) -> None:
    gh = _SpyGitHub(view_overrides={_ISSUE: view_payload})
    app, paths = _app(tmp_path, _config("macbook", default_host=False), gh, [])

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert [d["pr"] for d in detected] == [_PR], case
    assert gh.issue_view_calls == [_ISSUE], "the read was attempted, then found unproven"
    assert _foreign_record(paths) == {}, "an unproven PR must not be durably exempted"
    assert _recorded(paths)[0] == [str(_PR)], "the kept finding is announced as before"


def test_with_routing_off_the_finding_is_reported_exactly_as_before(tmp_path: Path) -> None:
    config = _config(None)
    gh = _SpyGitHub()
    app, paths = _app(tmp_path, config, gh, [_issue(_ISSUE, {"host:macbook"})])

    detected = app._detect_unauthorized_merges([_merged_worker_pr(_PR, _ISSUE, "sha-103")])

    assert detected == [
        {
            "pr": _PR,
            "issue": _ISSUE,
            "head": f"agent/issue-{_ISSUE}-fix",
            "decision": "missing",
            "reviewed_head_sha": None,
            "live_head_sha": "sha-103",
            "review_dispatch_enabled": config.review_dispatch.enabled,
        }
    ]
    assert gh.issue_view_calls == [] and gh.issue_list_states == [], (
        "routing off must not add an issue read"
    )
    state_keys, ring, db_rows = _recorded(paths)
    assert state_keys == [str(_PR)] and len(ring) == 1 and len(db_rows) == 1


def test_pr_that_links_no_issue_stays_in_scope_without_an_issue_read(tmp_path: Path) -> None:
    gh = _SpyGitHub()
    app, paths = _app(tmp_path, _config("workstation"), gh, [_issue(_ISSUE, {"host:macbook"})])
    unlinked = {
        **_merged_worker_pr(_PR, _ISSUE, "sha-103"),
        "headRefName": "agent/issue-hotfix",
        "body": "no closing keyword here",
    }

    detected = app._detect_unauthorized_merges([unlinked])

    assert [(d["pr"], d["issue"]) for d in detected] == [(_PR, None)]
    assert gh.issue_view_calls == [], "nothing to look up, so nothing to read"
    assert _recorded(paths)[0] == [str(_PR)]


def test_only_the_foreign_finding_is_dropped_from_a_mixed_pass(tmp_path: Path) -> None:
    gh = _SpyGitHub()
    app, paths = _app(
        tmp_path,
        _config("workstation"),
        gh,
        [_issue(_ISSUE, {"host:macbook"}), _issue(91, {"host:workstation"})],
    )

    detected = app._detect_unauthorized_merges(
        [_merged_worker_pr(_PR, _ISSUE, "sha-103"), _merged_worker_pr(101, 91, "sha-101")]
    )

    assert [(d["pr"], d["issue"]) for d in detected] == [(101, 91)]
    assert _recorded(paths)[0] == ["101"]
    assert set(gh.issue_view_calls) == {_ISSUE, 91}, "each linked issue is read once by number"
